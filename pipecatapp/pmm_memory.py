import sqlite3
import json
import time
import hashlib
import asyncio
import os
import uuid
from typing import Dict, Any, Optional, List

try:
    from pipecatapp.security import redact_sensitive_data, sanitize_data
except ImportError:
    try:
        from security import redact_sensitive_data, sanitize_data  # type: ignore[no-redef]
    except Exception:
        def redact_sensitive_data(text: Any, use_cache: bool = True) -> Any: return text  # type: ignore[misc]
        def sanitize_data(text: Any) -> Any: return text  # type: ignore[misc]

generate_key_pair: Any = None
sign_payload: Any = None
try:
    from pipecatapp.atproto_crypto import generate_key_pair, sign_payload
except Exception:
    try:
        from atproto_crypto import generate_key_pair, sign_payload  # type: ignore[no-redef]
    except Exception:
        pass

class PMMMemory:
    """A memory store based on the Persistent Mind Model's event-sourcing.

    This class implements a deterministic, event-sourced cognitive architecture
    for persistent AI memory. It uses a SQLite database as an append-only
    ledger for events.

    Attributes:
        db_path (str): The path to the SQLite database file.
        conn: The database connection object.
    """
    def __init__(self, db_path: str = "pmm_memory.db"):
        """Initializes the PMMMemory store.

        Args:
            db_path (str, optional): The path to the SQLite database file.
                Defaults to "pmm_memory.db".
        """
        self.db_path = os.path.expanduser(db_path)
        # Ensure the directory exists
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.conn = self._init_db()

        # Initialize cryptographic signing keys for provenance tracking
        priv_env = os.getenv("AGENT_PRIVATE_KEY_HEX")
        pub_env = os.getenv("AGENT_PUBLIC_KEY_HEX")
        if priv_env and pub_env:
            self.private_key_hex = priv_env
            self.public_key_hex = pub_env
        elif generate_key_pair:
            try:
                self.private_key_hex, self.public_key_hex = generate_key_pair()
            except Exception:
                self.private_key_hex, self.public_key_hex = "mock_private_key", "mock_public_key"
        else:
            self.private_key_hex, self.public_key_hex = "mock_private_key", "mock_public_key"

    def _init_db(self):
        """Initializes the SQLite database and creates the events table."""
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL,
                kind TEXT,
                content TEXT,
                meta TEXT,
                prev_hash TEXT,
                hash TEXT UNIQUE,
                ipfs_cid TEXT
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);")

        # Migration for existing databases
        cursor.execute("PRAGMA table_info(events)")
        columns = [row[1] for row in cursor.fetchall()]
        if "ipfs_cid" not in columns:
            cursor.execute("ALTER TABLE events ADD COLUMN ipfs_cid TEXT")

        # Gas Town Work Ledger (Beads) Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS work_items (
                id TEXT PRIMARY KEY,
                title TEXT,
                status TEXT,
                assignee_id TEXT,
                created_by TEXT,
                created_at REAL,
                updated_at REAL,
                parent_id TEXT,
                meta TEXT,
                validation_results TEXT
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_items_status ON work_items(status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_items_assignee ON work_items(assignee_id);")
        # Bolt ⚡ Optimization: Index created_at for faster sorting
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_items_created_at ON work_items(created_at);")
        # Bolt ⚡ Optimization: Composite index for agent stats
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_items_assignee_status ON work_items(assignee_id, status);")

        # DLQ Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS dlq (
                id TEXT PRIMARY KEY,
                event_type TEXT,
                payload TEXT,
                error_reason TEXT,
                status TEXT,
                retry_count INTEGER,
                retry_after REAL,
                created_at REAL,
                updated_at REAL,
                locked_by TEXT
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dlq_status ON dlq(status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dlq_event_type ON dlq(event_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dlq_retry_after ON dlq(retry_after);")

        conn.commit()
        return conn

    def _get_last_hash(self) -> Optional[str]:
        """Retrieves the hash of the most recent event in the ledger.

        Returns:
            The hash of the last event, or None if the ledger is empty.
        """
        cursor = self.conn.cursor()
        cursor.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1")
        result = cursor.fetchone()
        return result[0] if result else None

    def _calculate_hash(self, timestamp: float, kind: str, content: str, meta: Dict[str, Any], prev_hash: Optional[str]) -> str:
        """Calculates the SHA-256 hash for a new event.

        Args:
            timestamp (float): The event's timestamp.
            kind (str): The type of the event.
            content (str): The main content of the event.
            meta (Dict[str, Any]): a JSON-serializable dictionary of metadata.
            prev_hash (Optional[str]): The hash of the previous event.

        Returns:
            The calculated hex digest of the hash.
        """
        hasher = hashlib.sha256()
        payload = {
            "timestamp": timestamp,
            "kind": kind,
            "content": content,
            "meta": meta,
            "prev_hash": prev_hash,
        }
        hasher.update(json.dumps(payload, sort_keys=True).encode('utf-8'))
        return hasher.hexdigest()

    def add_event_sync(self, kind: str, content: str, meta: Optional[Dict[str, Any]] = None, provenance: Optional[Dict[str, Any]] = None) -> None:
        """Adds a new event to the memory ledger synchronously with PII scrubbing and provenance tracking.

        Args:
            kind (str): The type of event (e.g., 'user_message', 'assistant_message').
            content (str): The content of the event.
            meta (Optional[Dict[str, Any]], optional): Additional metadata.
                Defaults to None.
            provenance (Optional[Dict[str, Any]], optional): Provenance metadata.
        """
        meta = meta or {}
        timestamp = time.time()

        # Sanitize PII and sensitive data before committing to storage
        if isinstance(content, str):
            content = redact_sensitive_data(content)
        meta = sanitize_data(meta)

        # Attach standard provenance tracking
        prov = meta.get("provenance", {})
        if provenance:
            prov.update(provenance)

        prov.setdefault("agent_id", meta.get("agent_id", "default_agent"))
        prov.setdefault("prompt_version", meta.get("prompt_version", "1.0.0"))
        prov.setdefault("source_model", meta.get("source_model", "unknown"))
        prov.setdefault("timestamp", timestamp)

        # Cryptographically sign provenance metadata
        try:
            signable_payload = {k: v for k, v in prov.items() if k not in ("signature", "public_key")}
            signature = sign_payload(signable_payload, self.private_key_hex)
            prov["signature"] = signature
            prov["public_key"] = self.public_key_hex
        except Exception:
            pass

        meta["provenance"] = prov

        prev_hash = self._get_last_hash()
        event_hash = self._calculate_hash(timestamp, kind, content, meta, prev_hash)

        cursor = self.conn.cursor()
        cursor.execute("""
            INSERT INTO events (timestamp, kind, content, meta, prev_hash, hash)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (timestamp, kind, content, json.dumps(meta), prev_hash, event_hash))
        self.conn.commit()

        # Trigger notarization in the background or implicitly
        # We catch exceptions to prevent failing the primary SQLite insert if IPFS is down
        try:
            self.notarize_unpinned_events_sync(batch_size=10)
        except Exception:
            pass


    def notarize_unpinned_events_sync(self, batch_size: int = 50) -> int:
        """Finds events without an ipfs_cid and pins them to IPFS."""
        import urllib.request
        import urllib.error

        ipfs_api_url = os.environ.get("IPFS_API_URL", "http://127.0.0.1:5001")
        cursor = self.conn.cursor()
        cursor.execute("SELECT id, timestamp, kind, content, meta, prev_hash, hash FROM events WHERE ipfs_cid IS NULL ORDER BY id ASC LIMIT ?", (batch_size,))
        rows = cursor.fetchall()
        notarized_count = 0
        for row in rows:
            event_id, timestamp, kind, content, meta_str, prev_hash, ev_hash = row
            payload = {
                "id": event_id,
                "timestamp": timestamp,
                "kind": kind,
                "content": content,
                "meta": json.loads(meta_str) if meta_str else {},
                "prev_hash": prev_hash,
                "hash": ev_hash
            }
            try:
                boundary = uuid.uuid4().hex
                body_parts = [
                    f"--{boundary}",
                    'Content-Disposition: form-data; name="file"; filename="event.json"',
                    'Content-Type: application/json',
                    '',
                    json.dumps(payload, sort_keys=True),
                    f"--{boundary}--",
                    ''
                ]
                body = "\r\n".join(body_parts).encode('utf-8')

                req = urllib.request.Request(
                    f"{ipfs_api_url}/api/v0/add",
                    data=body,
                    headers={'Content-Type': f'multipart/form-data; boundary={boundary}'}
                )

                with urllib.request.urlopen(req, timeout=10) as response:
                    resp_data = json.loads(response.read().decode('utf-8'))
                    cid = resp_data["Hash"]
                    cursor.execute("UPDATE events SET ipfs_cid = ? WHERE id = ?", (cid, event_id))
                    self.conn.commit()
                    notarized_count += 1
            except Exception as e:
                # Log error or silently fail (we will retry next time)
                pass
        return notarized_count

    async def notarize_unpinned_events(self, batch_size: int = 50) -> int:
        """Finds events without an ipfs_cid and pins them to IPFS asynchronously."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.notarize_unpinned_events_sync, batch_size)

    async def add_event(self, kind: str, content: str, meta: Optional[Dict[str, Any]] = None, provenance: Optional[Dict[str, Any]] = None) -> None:
        """Adds a new event to the memory ledger asynchronously.

        Args:
            kind (str): The type of event (e.g., 'user_message', 'assistant_message').
            content (str): The content of the event.
            meta (Optional[Dict[str, Any]], optional): Additional metadata.
                Defaults to None.
            provenance (Optional[Dict[str, Any]], optional): Provenance metadata.
        """
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.add_event_sync, kind, content, meta, provenance)

    def purge_user_data_sync(self, identifier: str) -> Dict[str, Any]:
        """Purges or anonymizes events and work items associated with a specified user or session identifier.
        Enforces Multi-Party Consensus: Joint contributions/discussions are anonymized unless ALL participants request removal.

        Args:
            identifier (str): User ID, session ID, or username to purge.

        Returns:
            Dict[str, Any]: Summary dictionary with records_deleted and records_anonymized counts.
        """
        if not identifier:
            return {"records_deleted": 0, "records_anonymized": 0}

        cursor = self.conn.cursor()
        deleted_count = 0
        anonymized_count = 0

        # Fetch candidate events matching identifier
        cursor.execute("""
            SELECT id, meta, content FROM events
            WHERE (json_extract(meta, '$.user_id') = ?
               OR json_extract(meta, '$.session_id') = ?
               OR json_extract(meta, '$.created_by') = ?
               OR json_extract(meta, '$.assignee_id') = ?
               OR meta LIKE ?)
               AND kind NOT IN ('gdpr_erasure_audit', 'gdpr_export_audit')
        """, (identifier, identifier, identifier, identifier, f'%"{identifier}"%'))
        candidate_events = cursor.fetchall()

        events_to_delete = []
        events_to_anonymize = []

        for evt_id, meta_json, content in candidate_events:
            meta = json.loads(meta_json) if meta_json else {}
            participants = set(meta.get("participant_ids", []))

            # If user_id is in meta, count it as participant
            if meta.get("user_id"):
                participants.add(meta["user_id"])
            if meta.get("created_by"):
                participants.add(meta["created_by"])

            # Check removal request history
            removal_requests = set(meta.get("removal_requested_by", []))
            removal_requests.add(identifier)
            meta["removal_requested_by"] = list(removal_requests)

            # If multi-party discussion (>1 participant) and NOT all participants have requested removal
            if len(participants) > 1 and not (participants <= removal_requests):
                # Anonymize personal contribution while keeping discussion structure
                anonymized_content = "[REDACTED_BY_USER_REQUEST]"
                events_to_anonymize.append((anonymized_content, json.dumps(meta), evt_id))
            else:
                # Single-party OR consensus reached by all participants
                events_to_delete.append(evt_id)

        # Execute event deletions
        if events_to_delete:
            placeholders = ",".join("?" * len(events_to_delete))
            cursor.execute(f"DELETE FROM events WHERE id IN ({placeholders})", events_to_delete)
            deleted_count += cursor.rowcount

        # Execute event anonymizations
        if events_to_anonymize:
            cursor.executemany("UPDATE events SET content = ?, meta = ? WHERE id = ?", events_to_anonymize)
            anonymized_count += len(events_to_anonymize)

        # Work items purge logic
        cursor.execute("""
            DELETE FROM work_items
            WHERE created_by = ?
               OR assignee_id = ?
               OR json_extract(meta, '$.user_id') = ?
               OR json_extract(meta, '$.session_id') = ?
               OR meta LIKE ?
        """, (identifier, identifier, identifier, identifier, f'%"{identifier}"%'))
        deleted_count += cursor.rowcount

        self.conn.commit()

        # Record erasure audit log event
        self.add_event_sync("gdpr_erasure_audit", f"Purge request processed for identifier {identifier}", {
            "action": "erasure",
            "target_identifier": identifier,
            "records_deleted": deleted_count,
            "records_anonymized": anonymized_count
        })

        return {"records_deleted": deleted_count, "records_anonymized": anonymized_count}

    async def purge_user_data(self, identifier: str) -> Dict[str, Any]:
        """Purges user data asynchronously."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.purge_user_data_sync, identifier)

    def export_user_data_sync(self, identifier: str) -> Dict[str, Any]:
        """Exports all events and work items for a specified identifier (GDPR Data Portability / Article 20).

        Args:
            identifier (str): User ID or session ID.

        Returns:
            Dict[str, Any]: Structured dictionary containing events and work items.
        """
        if not identifier:
            return {"identifier": identifier, "events": [], "work_items": []}

        cursor = self.conn.cursor()

        # Retrieve events
        cursor.execute("""
            SELECT id, timestamp, kind, content, meta, ipfs_cid FROM events
            WHERE json_extract(meta, '$.user_id') = ?
               OR json_extract(meta, '$.session_id') = ?
               OR json_extract(meta, '$.created_by') = ?
               OR json_extract(meta, '$.assignee_id') = ?
               OR meta LIKE ?
            ORDER BY id ASC
        """, (identifier, identifier, identifier, identifier, f'%"{identifier}"%'))
        events = []
        for row in cursor.fetchall():
            meta = json.loads(row[4]) if row[4] else {}
            events.append({
                "id": row[0],
                "timestamp": row[1],
                "kind": row[2],
                "content": row[3],
                "meta": meta,
                "ipfs_cid": row[5]
            })

        # Retrieve work items
        cursor.execute("""
            SELECT * FROM work_items
            WHERE created_by = ?
               OR assignee_id = ?
               OR json_extract(meta, '$.user_id') = ?
               OR json_extract(meta, '$.session_id') = ?
               OR meta LIKE ?
            ORDER BY created_at ASC
        """, (identifier, identifier, identifier, identifier, f'%"{identifier}"%'))
        rows = cursor.fetchall()
        columns = [desc[0] for desc in cursor.description]
        work_items = []
        for row in rows:
            item = dict(zip(columns, row))
            item['meta'] = json.loads(item['meta']) if item['meta'] else {}
            item['validation_results'] = json.loads(item['validation_results']) if item['validation_results'] else {}
            work_items.append(item)

        # Record export audit log event
        self.add_event_sync("gdpr_export_audit", f"Exported data for identifier {identifier}", {
            "action": "export",
            "target_identifier": identifier,
            "exported_events_count": len(events),
            "exported_work_items_count": len(work_items)
        })

        return {
            "identifier": identifier,
            "exported_at": time.time(),
            "events": events,
            "work_items": work_items
        }

    async def export_user_data(self, identifier: str) -> Dict[str, Any]:
        """Exports user data asynchronously."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.export_user_data_sync, identifier)

    def get_events_sync(self, kind: Optional[str] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Retrieves the most recent events from the ledger synchronously.

        Args:
            kind (Optional[str], optional): The type of events to retrieve.
                If None, retrieves all kinds. Defaults to None.
            limit (int, optional): The maximum number of events to retrieve.
                Defaults to 10.

        Returns:
            A list of dictionaries, where each dictionary represents an event.
        """
        cursor = self.conn.cursor()
        if kind:
            cursor.execute("SELECT id, timestamp, kind, content, meta, ipfs_cid FROM events WHERE kind = ? ORDER BY id DESC LIMIT ?", (kind, limit))
        else:
            cursor.execute("SELECT id, timestamp, kind, content, meta, ipfs_cid FROM events ORDER BY id DESC LIMIT ?", (limit,))
        rows = cursor.fetchall()
        events = []
        for row in rows:
            meta = json.loads(row[4]) if row[4] else {}
            events.append({
                "id": row[0],
                "timestamp": row[1],
                "kind": row[2],
                "content": row[3],
                "meta": meta,
                "ipfs_cid": row[5]
            })
        return list(reversed(events))

    async def get_events(self, kind: Optional[str] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Retrieves the most recent events from the ledger asynchronously.

        Args:
            kind (Optional[str], optional): The type of events to retrieve.
                If None, retrieves all kinds. Defaults to None.
            limit (int, optional): The maximum number of events to retrieve.
                Defaults to 10.

        Returns:
            A list of dictionaries, where each dictionary represents an event.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.get_events_sync, kind, limit)

    # -------------------------------------------------------------------------
    # Gas Town Work Ledger Methods
    # -------------------------------------------------------------------------

    def create_work_item_sync(self, title: str, created_by: str, assignee_id: str | None = None, parent_id: str | None = None, meta: Optional[Dict] = None) -> str:
        """Creates a new work item in the ledger."""
        item_id = str(uuid.uuid4())[:8] # Short ID like 'a1b2c3d4'
        timestamp = time.time()
        meta = meta or {}

        cursor = self.conn.cursor()
        cursor.execute("""
            INSERT INTO work_items (id, title, status, assignee_id, created_by, created_at, updated_at, parent_id, meta, validation_results)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (item_id, title, "open", assignee_id, created_by, timestamp, timestamp, parent_id, json.dumps(meta), json.dumps({})))
        self.conn.commit()

        # Also log as an event for audit trail
        self.add_event_sync("work_item_created", f"Created work item {item_id}: {title}", {"work_item_id": item_id, "creator": created_by})

        return item_id

    async def create_work_item(self, title: str, created_by: str, assignee_id: str | None = None, parent_id: str | None = None, meta: Optional[Dict] = None) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.create_work_item_sync, title, created_by, assignee_id, parent_id, meta)

    def update_work_item_sync(self, item_id: str, status: str | None = None, assignee_id: str | None = None, validation_results: Optional[Dict] = None, meta_update: Optional[Dict] = None) -> bool:
        """Updates an existing work item."""
        cursor = self.conn.cursor()

        # Build update query dynamically
        updates = ["updated_at = ?"]
        params: List[Any] = [time.time()]

        if status:
            updates.append("status = ?")
            params.append(status)
        if assignee_id:
            updates.append("assignee_id = ?")
            params.append(assignee_id)
        if validation_results:
            updates.append("validation_results = ?")
            params.append(json.dumps(validation_results))

        # Fetch existing meta to merge if needed, or simple overwrite?
        # For simplicity, we'll fetch-merge-update if meta_update is present
        if meta_update:
            cursor.execute("SELECT meta FROM work_items WHERE id = ?", (item_id,))
            row = cursor.fetchone()
            if not row:
                return False
            current_meta = json.loads(row[0])
            current_meta.update(meta_update)
            updates.append("meta = ?")
            params.append(json.dumps(current_meta))

        params.append(item_id)

        sql = f"UPDATE work_items SET {', '.join(updates)} WHERE id = ?"
        cursor.execute(sql, params)
        self.conn.commit()

        if cursor.rowcount > 0:
            self.add_event_sync("work_item_updated", f"Updated work item {item_id}", {"updates": updates})
            return True
        return False

    async def update_work_item(self, item_id: str, status: str | None = None, assignee_id: str | None = None, validation_results: Optional[Dict] = None, meta_update: Optional[Dict] = None) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.update_work_item_sync, item_id, status, assignee_id, validation_results, meta_update)

    def get_work_item_sync(self, item_id: str) -> Optional[Dict]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM work_items WHERE id = ?", (item_id,))
        row = cursor.fetchone()
        if not row:
            return None

        # Map columns to dict
        columns = [description[0] for description in cursor.description]
        item = dict(zip(columns, row))
        item['meta'] = json.loads(item['meta']) if item['meta'] else {}
        item['validation_results'] = json.loads(item['validation_results']) if item['validation_results'] else {}
        return item

    async def get_work_item(self, item_id: str) -> Optional[Dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.get_work_item_sync, item_id)

    def list_work_items_sync(self, status: str | None = None, assignee_id: str | None = None, limit: int = 50) -> List[Dict]:
        cursor = self.conn.cursor()
        query = "SELECT * FROM work_items"
        conditions = []
        params: List[Any] = []

        if status:
            conditions.append("status = ?")
            params.append(status)
        if assignee_id:
            conditions.append("assignee_id = ?")
            params.append(assignee_id)

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        cursor.execute(query, params)
        rows = cursor.fetchall()

        columns = [description[0] for description in cursor.description]
        results = []
        for row in rows:
            item = dict(zip(columns, row))
            item['meta'] = json.loads(item['meta']) if item['meta'] else {}
            item['validation_results'] = json.loads(item['validation_results']) if item['validation_results'] else {}
            results.append(item)
        return results

    async def list_work_items(self, status: str | None = None, assignee_id: str | None = None, limit: int = 50) -> List[Dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.list_work_items_sync, status, assignee_id, limit)


    def sync_work_items_sync(self, remote_items: List[Dict]) -> List[Dict]:
        """Merges remote work items into the local ledger, resolving conflicts by updated_at."""
        if not remote_items:
            return []

        cursor = self.conn.cursor()
        merged_items = []

        # Extract all remote item IDs to fetch existing ones in batches
        r_ids = [r_item['id'] for r_item in remote_items]
        existing_map = {}
        batch_size = 999
        for i in range(0, len(r_ids), batch_size):
            batch_ids = r_ids[i:i + batch_size]
            placeholders = ",".join("?" * len(batch_ids))
            cursor.execute(f"SELECT id, updated_at FROM work_items WHERE id IN ({placeholders})", batch_ids)
            for row in cursor.fetchall():
                existing_map[row[0]] = row[1]

        to_insert = []
        to_update = []

        for r_item in remote_items:
            r_id = r_item['id']
            if r_id not in existing_map:
                to_insert.append((
                    r_item['id'],
                    r_item['title'],
                    r_item['status'],
                    r_item.get('assignee_id'),
                    r_item['created_by'],
                    r_item['created_at'],
                    r_item['updated_at'],
                    r_item.get('parent_id'),
                    json.dumps(r_item.get('meta', {})),
                    json.dumps(r_item.get('validation_results', {}))
                ))
                existing_map[r_id] = r_item['updated_at']
                merged_items.append(r_item)
            elif r_item['updated_at'] > existing_map[r_id]:
                to_update.append((
                    r_item['title'],
                    r_item['status'],
                    r_item.get('assignee_id'),
                    r_item['updated_at'],
                    r_item.get('parent_id'),
                    json.dumps(r_item.get('meta', {})),
                    json.dumps(r_item.get('validation_results', {})),
                    r_id
                ))
                existing_map[r_id] = r_item['updated_at']
                merged_items.append(r_item)

        if to_insert:
            cursor.executemany("""
                INSERT INTO work_items (id, title, status, assignee_id, created_by, created_at, updated_at, parent_id, meta, validation_results)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, to_insert)

        if to_update:
            cursor.executemany("""
                UPDATE work_items
                SET title = ?, status = ?, assignee_id = ?, updated_at = ?, parent_id = ?, meta = ?, validation_results = ?
                WHERE id = ?
            """, to_update)

        self.conn.commit()
        return merged_items

    async def sync_work_items(self, remote_items: List[Dict]) -> List[Dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.sync_work_items_sync, remote_items)

    def get_work_items_since_sync(self, since_timestamp: float) -> List[Dict]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM work_items WHERE updated_at > ?", (since_timestamp,))
        rows = cursor.fetchall()
        columns = [description[0] for description in cursor.description]
        items = []
        for row in rows:
            item = dict(zip(columns, row))
            item['meta'] = json.loads(item['meta']) if item['meta'] else {}
            item['validation_results'] = json.loads(item['validation_results']) if item['validation_results'] else {}
            items.append(item)
        return items

    async def get_work_items_since(self, since_timestamp: float) -> List[Dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.get_work_items_since_sync, since_timestamp)

    def get_agent_stats_sync(self, assignee_id: str) -> Dict[str, Any]:
        """Aggregates work statistics for a specific agent."""
        cursor = self.conn.cursor()

        # Bolt ⚡ Optimization: Use a single query for all stats to reduce overhead
        cursor.execute("""
            SELECT
                COUNT(*),
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END),
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END)
            FROM work_items
            WHERE assignee_id = ?
        """, (assignee_id,))

        row = cursor.fetchone()

        total_tasks = row[0]
        # SQLite SUM() can return None if there are no rows, but since we count(*), if count is 0, sums are None.
        completed_tasks = row[1] if row[1] is not None else 0
        failed_tasks = row[2] if row[2] is not None else 0

        success_rate = (completed_tasks / total_tasks * 100) if total_tasks > 0 else 0.0

        return {
            "assignee_id": assignee_id,
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "failed_tasks": failed_tasks,
            "success_rate": round(success_rate, 2)
        }

    async def get_agent_stats(self, assignee_id: str) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.get_agent_stats_sync, assignee_id)

    # -------------------------------------------------------------------------
    # Dead Letter Queue (DLQ) Methods
    # -------------------------------------------------------------------------

    def enqueue_dlq_item_sync(self, event_type: str, payload: Dict[str, Any], error_reason: str, retry_count: int = 0) -> str:
        """Enqueues a failed event into the Dead Letter Queue."""
        item_id = str(uuid.uuid4())
        timestamp = time.time()
        retry_after = timestamp

        cursor = self.conn.cursor()
        cursor.execute("""
            INSERT INTO dlq (id, event_type, payload, error_reason, status, retry_count, retry_after, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (item_id, event_type, json.dumps(payload), error_reason, "PENDING", retry_count, retry_after, timestamp, timestamp))
        self.conn.commit()
        return item_id

    async def enqueue_dlq_item(self, event_type: str, payload: Dict[str, Any], error_reason: str, retry_count: int = 0) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.enqueue_dlq_item_sync, event_type, payload, error_reason, retry_count)

    def claim_dlq_item_sync(self, worker_id: str, supported_types: Optional[List[str]] = None) -> Optional[Dict]:
        """Atomically claims a PENDING DLQ item for processing."""
        cursor = self.conn.cursor()
        now = time.time()

        # Build query filters
        type_filter = ""
        params: List[Any] = [now]
        if supported_types:
            placeholders = ",".join("?" * len(supported_types))
            type_filter = f"AND event_type IN ({placeholders})"
            params.extend(supported_types)

        # Retry loop for optimistic concurrency (simulating SKIP LOCKED)
        for _ in range(3):
            # 1. Find a candidate
            query = f"""
                SELECT id FROM dlq
                WHERE status = 'PENDING'
                  AND retry_after <= ?
                  {type_filter}
                ORDER BY created_at ASC
                LIMIT 1
            """
            cursor.execute(query, params)
            row = cursor.fetchone()

            if not row:
                return None # Queue empty

            item_id = row[0]

            # 2. Try to lock it
            update_query = """
                UPDATE dlq
                SET status = 'PROCESSING', locked_by = ?, updated_at = ?
                WHERE id = ? AND status = 'PENDING'
            """
            cursor.execute(update_query, (worker_id, now, item_id))
            self.conn.commit()

            if cursor.rowcount == 1:
                # Successfully claimed
                cursor.execute("SELECT * FROM dlq WHERE id = ?", (item_id,))
                row = cursor.fetchone()
                columns = [description[0] for description in cursor.description]
                item = dict(zip(columns, row))
                item['payload'] = json.loads(item['payload']) if item['payload'] else {}
                return item
            else:
                # Race condition: someone else claimed it, loop again
                continue

        return None

    async def claim_dlq_item(self, worker_id: str, supported_types: Optional[List[str]] = None) -> Optional[Dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.claim_dlq_item_sync, worker_id, supported_types)

    def update_dlq_item_sync(self, item_id: str, status: str, result: str | None = None, retry_after: float | None = None, increment_retry: bool = False) -> bool:
        """Updates the status of a DLQ item."""
        cursor = self.conn.cursor()
        now = time.time()

        updates = ["status = ?", "updated_at = ?", "locked_by = NULL"]
        params = [status, now]

        if increment_retry:
             updates.append("retry_count = retry_count + 1")

        if retry_after is not None:
            updates.append("retry_after = ?")
            params.append(retry_after)

        if result:
             updates.append("error_reason = ?")
             params.append(result)

        params.append(item_id)

        sql = f"UPDATE dlq SET {', '.join(updates)} WHERE id = ?"
        cursor.execute(sql, params)
        self.conn.commit()
        return cursor.rowcount > 0

    async def update_dlq_item(self, item_id: str, status: str, result: str | None = None, retry_after: float | None = None, increment_retry: bool = False) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.update_dlq_item_sync, item_id, status, result, retry_after, increment_retry)

    def close(self):
        """Closes the database connection."""
        if self.conn:
            self.conn.close()
