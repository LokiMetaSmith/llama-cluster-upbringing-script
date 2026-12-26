/**
 * ========================================================================
 *   COMMANDDECK FRONTEND SCRIPT — CODENAME: NERV
 *   Real-time system orchestration controller and sci-fi tactical clock
 * ========================================================================
 */

document.addEventListener('DOMContentLoaded', () => {
    // Current log offset for API polling
    let logOffset = 0;
    let pollInterval = null;
    let isRunning = false;

    // --- DOM Elements ---
    const clockEl = document.getElementById('deck-clock');
    const dateEl = document.getElementById('deck-date');
    const sysStatusText = document.getElementById('system-status-text');
    const statusDot = document.querySelector('.system-status-indicator .pulsing-dot');

    const tabBtns = document.querySelectorAll('.tab-menu .tab-btn');
    const tabContents = document.querySelectorAll('.tab-content');

    const nodeRoleSelect = document.getElementById('node-role');
    const controllerIpGroup = document.getElementById('controller-ip-group');
    const controllerIpInput = document.getElementById('controller-ip');
    const sshUserInput = document.getElementById('ssh-user');
    const ansibleTagsInput = document.getElementById('ansible-tags');

    const startBootstrapBtn = document.getElementById('start-bootstrap-btn');
    const runValidateBtn = document.getElementById('run-validate-btn');
    const runHealBtn = document.getElementById('run-heal-btn');
    const runAuditBtn = document.getElementById('run-audit-btn');
    const auditVerdictBadge = document.getElementById('audit-verdict-badge');
    const auditVerdictReason = document.getElementById('audit-verdict-reason');
    const auditGrid = document.getElementById('audit-grid');
    const auditTableWrap = document.getElementById('audit-table-wrap');
    const auditTableBody = document.getElementById('audit-table-body');
    const stopTaskBtn = document.getElementById('stop-task-btn');
    const exitDeckBtn = document.getElementById('exit-deck-btn');

    const terminalScreen = document.getElementById('terminal-screen');
    const activeTaskName = document.getElementById('active-task-name');
    const taskStatusBadge = document.getElementById('task-status-badge');
    const consoleHeader = document.getElementById('console-header');

    const edgeMidModelsList = document.getElementById('edge-mid-models-list');
    const coreModelsList = document.getElementById('core-models-list');
    const filterBtns = document.querySelectorAll('.model-filter-row .filter-btn');

    // --- 1. Real-Time Clock & Date ---
    function updateClock() {
        const now = new Date();
        const hrs = String(now.getHours()).padStart(2, '0');
        const mins = String(now.getMinutes()).padStart(2, '0');
        const secs = String(now.getSeconds()).padStart(2, '0');
        clockEl.textContent = `${hrs}:${mins}:${secs}`;

        const year = now.getFullYear();
        const month = String(now.getMonth() + 1).padStart(2, '0');
        const date = String(now.getDate()).padStart(2, '0');
        dateEl.textContent = `${year}.${month}.${date}`;
    }
    setInterval(updateClock, 1000);
    updateClock();

    // --- Idle screensaver (burn-in prevention) ---
    // After inactivity, cover the deck with a slowly panning, rotating
    // overlay. Suppressed while a task is polling (pollInterval set) so
    // live progress is never hidden. Override with ?saver=<seconds>
    // (0 disables).
    const screensaverEl = document.getElementById('screensaver');
    const saverParam = Number(new URLSearchParams(window.location.search).get('saver'));
    const screensaverIdleMs = Number.isFinite(saverParam) && saverParam >= 0
        ? saverParam * 1000
        : 180000;
    let lastActivity = Date.now();
    let screensaverActive = false;
    let screensaverSlideTimer = null;

    function showScreensaver() {
        if (screensaverActive || screensaverIdleMs === 0 || pollInterval) return;
        screensaverActive = true;
        screensaverEl.dataset.slide = '0';
        screensaverEl.classList.remove('hidden');
        screensaverEl.setAttribute('aria-hidden', 'false');
        let slide = 0;
        screensaverSlideTimer = setInterval(() => {
            slide = (slide + 1) % 3;
            screensaverEl.dataset.slide = String(slide);
        }, 30000);
    }

    function hideScreensaver() {
        if (!screensaverActive) return;
        screensaverActive = false;
        screensaverEl.classList.add('hidden');
        screensaverEl.setAttribute('aria-hidden', 'true');
        clearInterval(screensaverSlideTimer);
        screensaverSlideTimer = null;
    }

    function noteActivity() {
        lastActivity = Date.now();
        hideScreensaver();
    }

    if (screensaverIdleMs > 0) {
        ['pointerdown', 'keydown', 'wheel', 'touchstart'].forEach((evt) => {
            document.addEventListener(evt, noteActivity, { passive: true });
        });
        setInterval(() => {
            if (Date.now() - lastActivity >= screensaverIdleMs) showScreensaver();
        }, 5000);
    }

    // --- 2. Inner Panel Tabs Switching ---
    tabBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            const targetId = btn.getAttribute('data-target');

            tabBtns.forEach(b => b.classList.remove('active'));
            tabContents.forEach(c => c.classList.remove('active'));

            btn.classList.add('active');
            document.getElementById(targetId).classList.add('active');

            // Lazily populate the self-assessment panel on first view.
            if (targetId === 'diagnostics-tab' && !auditLoaded) {
                auditLoaded = true;
                runNodeAudit(false);
            }
        });
    });

    // Left Panel Tab Switching via Alt+1..3
    document.addEventListener('keydown', (e) => {
        if (e.altKey && !e.ctrlKey && !e.shiftKey && e.key >= '1' && e.key <= '3') {
            e.preventDefault();
            const tabIndex = parseInt(e.key) - 1;
            const targetBtn = tabBtns[tabIndex];
            if (targetBtn) {
                targetBtn.click();
                targetBtn.focus();
            }
        }
    });

    // --- 3. Dynamic Node Role Inputs ---
    nodeRoleSelect.addEventListener('change', () => {
        if (nodeRoleSelect.value === 'worker') {
            controllerIpGroup.classList.remove('hidden');
        } else {
            controllerIpGroup.classList.add('hidden');
        }
    });

    // --- 4. Models Catalog Dynamic Rendering ---
    async function loadModels() {
        try {
            const response = await fetch('/api/models');
            if (!response.ok) throw new Error("API error");
            const data = await response.json();

            renderModelsList(edgeMidModelsList, data.edge_mid);
            renderModelsList(coreModelsList, data.core);
        } catch (e) {
            console.error("Failed to load models list:", e);
            edgeMidModelsList.innerHTML = `<div class="loading-placeholder error">Error loading models list.</div>`;
            coreModelsList.innerHTML = `<div class="loading-placeholder error">Error loading models list.</div>`;
        }
    }

    function renderModelsList(container, models) {
        container.innerHTML = '';
        if (models.length === 0) {
            container.innerHTML = `<div class="loading-placeholder">No models registered in this tier.</div>`;
            return;
        }

        models.forEach(model => {
            const card = document.createElement('div');
            card.className = 'model-card';

            const isHeavy = model.memory_mb >= 8192;
            const ramClass = isHeavy ? 'model-ram heavy-ram' : 'model-ram';
            const ramLabel = isHeavy ? 'CORE REQUIRED' : 'MID-TIER OK';

            card.innerHTML = `
                <div class="model-name" title="${model.name}">${model.name}</div>
                <div class="model-meta">
                    <span>CAT: ${model.category.toUpperCase()}</span>
                    <span class="${ramClass}">${model.memory_gb} GB VRAM [${ramLabel}]</span>
                </div>
                <button class="btn-deploy-model" data-category="${model.category}">
                    DEPLOY EXPERT (${model.category.toUpperCase()})
                </button>
            `;

            // Bind individual model button
            const deployBtn = card.querySelector('.btn-deploy-model');
            deployBtn.addEventListener('click', () => {
                triggerTask('deploy_model', { category: model.category }, `DEPLOY MODEL [${model.name}]`);
            });

            container.appendChild(card);
        });
    }

    // --- 5. Catalog Filters ---
    filterBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            const filterValue = btn.getAttribute('data-filter');
            filterBtns.forEach(b => b.classList.remove('active'));
            btn.classList.add('active');

            const sections = document.querySelectorAll('.tier-section');
            sections.forEach(sec => {
                const tier = sec.getAttribute('data-tier');
                if (filterValue === 'all' || filterValue === tier) {
                    sec.classList.remove('hidden');
                } else {
                    sec.classList.add('hidden');
                }
            });
        });
    });

    // --- 6. API Task Run Gateway ---
    async function triggerTask(action, params = {}, displayName = '') {
        if (isRunning) return;

        writeToTerminal(`\n>>> INITIATING PROCESS: ${displayName || action.toUpperCase()}...\n`);

        try {
            const response = await fetch('/api/run', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action, params })
            });

            if (!response.ok) {
                const errData = await response.json();
                throw new Error(errData.error || "Execution failed");
            }

            // Reset log buffer offset & set status to active
            logOffset = 0;
            setSystemStatusActive(displayName || action.toUpperCase());
            startLogPolling();

        } catch (e) {
            writeToTerminal(`\n❌ ERROR STARTING TASK: ${e.message}\n`);
            setSystemStatusIdle();
        }
    }

    // --- 7. Real-Time Logs Polling ---
    function startLogPolling() {
        if (pollInterval) clearInterval(pollInterval);
        pollInterval = setInterval(pollLogsAndStatus, 2000);
    }

    function stopLogPolling() {
        if (pollInterval) {
            clearInterval(pollInterval);
            pollInterval = null;
        }
    }

    async function pollLogsAndStatus() {
        try {
            // 1. Fetch incremental logs
            const logResponse = await fetch(`/api/logs?offset=${logOffset}`);
            if (logResponse.ok) {
                const logData = await logResponse.json();
                if (logData.lines && logData.lines.length > 0) {
                    logData.lines.forEach(line => writeToTerminal(line));
                    logOffset = logData.next_offset;
                }
            }

            // 2. Fetch process state
            const statusResponse = await fetch('/api/status');
            if (statusResponse.ok) {
                const statusData = await statusResponse.json();
                if (statusData.status !== 'running') {
                    // Task has completed
                    stopLogPolling();
                    setSystemStatusIdle(statusData.status, statusData.exit_code);

                    // Do a final logs fetch just to make sure we caught everything
                    const finalLogResponse = await fetch(`/api/logs?offset=${logOffset}`);
                    if (finalLogResponse.ok) {
                        const finalLogData = await finalLogResponse.json();
                        finalLogData.lines.forEach(line => writeToTerminal(line));
                    }
                }
            }
        } catch (e) {
            console.error("Error during log polling:", e);
        }
    }

    // --- Mindwalk-Inspired Real-Time Telemetry Tracking ---
    let sessionTelemetry = [];
    const timelineRail = document.getElementById('timeline-rail');
    const hudActionsCount = document.getElementById('hud-actions-count');
    const hudEditsCount = document.getElementById('hud-edits-count');
    const hudErrorsCount = document.getElementById('hud-errors-count');
    const hudChurnCount = document.getElementById('hud-churn-count');
    const playheadStatus = document.getElementById('timeline-playback-status');

    function resetTelemetry() {
        sessionTelemetry = [];
        if (timelineRail) {
            timelineRail.innerHTML = '<span class="timeline-empty-hint" style="color: var(--nerv-text-muted); font-size: 8px; font-family: \'Share Tech Mono\', monospace; text-transform: uppercase;">Awaiting operational telemetry...</span>';
        }
        if (hudActionsCount) hudActionsCount.textContent = '0';
        if (hudEditsCount) hudEditsCount.textContent = '0';
        if (hudErrorsCount) hudErrorsCount.textContent = '0';
        if (hudChurnCount) hudChurnCount.textContent = '0';
        if (playheadStatus) playheadStatus.textContent = 'PLAYHEAD: READY';
    }

    function addTelemetryTick(action, isError, summary) {
        if (!timelineRail) return;

        // Clear the placeholder hint on first event
        const hint = timelineRail.querySelector('.timeline-empty-hint');
        if (hint) {
            timelineRail.innerHTML = '';
        }

        const seq = sessionTelemetry.length;
        sessionTelemetry.push({ seq, action, isError, summary });

        // Create Tick Element
        const tick = document.createElement('div');
        tick.className = 'timeline-tick';

        // Color coding based on Mindwalk cool/warm observation/mutation model
        if (isError) {
            tick.classList.add('tick-error');
        } else if (action === 'edit' || action === 'verify') {
            tick.classList.add('tick-warm');
        } else {
            tick.classList.add('tick-cool');
        }

        // Tooltip for inspection
        const tooltip = document.createElement('div');
        tooltip.className = 'timeline-tick-tooltip';
        tooltip.innerHTML = `STEP #${seq} [${action.toUpperCase()}]<br>${summary}`;
        tick.appendChild(tooltip);

        timelineRail.appendChild(tick);

        // Scroll rail to show latest ticks if overflowed
        timelineRail.scrollLeft = timelineRail.scrollWidth;

        // Update HUD metrics
        const totalActions = sessionTelemetry.length;
        const editsCount = sessionTelemetry.filter(e => e.action === 'edit').length;
        const errorsCount = sessionTelemetry.filter(e => e.isError).length;
        const churnCount = editsCount >= 3 ? Math.floor(editsCount / 3) : 0;

        if (hudActionsCount) hudActionsCount.textContent = totalActions;
        if (hudEditsCount) hudEditsCount.textContent = editsCount;
        if (hudErrorsCount) hudErrorsCount.textContent = errorsCount;
        if (hudChurnCount) hudChurnCount.textContent = churnCount;

        if (playheadStatus) {
            playheadStatus.textContent = `PLAYHEAD: STEP #${seq} - ${action.toUpperCase()} (${summary})`;
        }
    }

    function parseTelemetryFromLog(cleanText) {
        // Simple heuristic search on logs to detect agent actions
        const lowerText = cleanText.toLowerCase();

        let action = null;
        let isError = false;
        let summary = "";

        if (lowerText.includes('error') || lowerText.includes('failed') || lowerText.includes('exception') || lowerText.includes('fatal')) {
            isError = true;
        }

        if (lowerText.includes('edit') || lowerText.includes('write') || lowerText.includes('modifying') || lowerText.includes('patch')) {
            action = 'edit';
            summary = 'Modifying codebase source files';
        } else if (lowerText.includes('search') || lowerText.includes('find') || lowerText.includes('grep') || lowerText.includes('query')) {
            action = 'search';
            summary = 'Scanning repository structure';
        } else if (lowerText.includes('verify') || lowerText.includes('validate') || lowerText.includes('checking') || lowerText.includes('playbook')) {
            action = 'verify';
            summary = 'Executing verification checks';
        } else if (lowerText.includes('running') || lowerText.includes('executing') || lowerText.includes('command') || lowerText.includes('bash')) {
            action = 'exec';
            summary = 'Running system processes';
        }

        if (action) {
            // Trim summary to fit nicely in tooltip
            if (cleanText.trim().length > 0) {
                const lines = cleanText.split('\n');
                const firstLine = lines[0].substring(0, 40);
                summary = firstLine.replace(/[>[✓✗!\]*]/g, '').trim() || summary;
            }
            addTelemetryTick(action, isError, summary);
        }
    }

    function writeToTerminal(text) {
        // Simple ANSI terminal clean handler (remove color markers if simple pre-wrap)
        // Basic clean for cleaner reading:
        let cleanText = text.replace(/\x1B\[[0-9;]*[a-zA-Z]/g, '');
        parseTelemetryFromLog(cleanText);

        // Append text node
        const lineEl = document.createElement('span');
        lineEl.className = 'terminal-line';
        lineEl.textContent = cleanText;
        terminalScreen.appendChild(lineEl);

        // Scroll terminal to the bottom
        terminalScreen.scrollTop = terminalScreen.scrollHeight;
    }

    // --- 8. UI State Modifiers ---
    function setSystemStatusActive(taskName) {
        isRunning = true;
        resetTelemetry();
        sysStatusText.textContent = "ACTIVE OPERATION RUNNING";
        statusDot.className = 'pulsing-dot active-dot';

        activeTaskName.textContent = taskName;
        taskStatusBadge.textContent = "RUNNING";
        consoleHeader.className = 'panel-header alert-themed';

        // Disable execution actions
        startBootstrapBtn.disabled = true;
        runValidateBtn.disabled = true;
        runHealBtn.disabled = true;
        stopTaskBtn.classList.remove('hidden');

        document.querySelectorAll('.btn-deploy-model').forEach(b => b.disabled = true);
    }

    function setSystemStatusIdle(finalState = 'idle', exitCode = 0) {
        isRunning = false;

        if (finalState === 'finished') {
            sysStatusText.textContent = "SYSTEM NOMINAL";
            statusDot.className = 'pulsing-dot ok-dot';
            taskStatusBadge.textContent = "FINISHED";
            consoleHeader.className = 'panel-header';
            writeToTerminal(`\n[✓] TASK COMPLETED SUCCESSFULLY.\n`);
        } else if (finalState === 'error') {
            sysStatusText.textContent = "SYSTEM NOMINAL // PREVIOUS FAILURE";
            statusDot.className = 'pulsing-dot error-dot';
            taskStatusBadge.textContent = "FAILED";
            consoleHeader.className = 'panel-header alert-themed';
            writeToTerminal(`\n[✗] TASK TERMINATED WITH EXIT CODE: ${exitCode}\n`);
        } else {
            sysStatusText.textContent = "SYSTEM NOMINAL";
            statusDot.className = 'pulsing-dot ok-dot';
            taskStatusBadge.textContent = "CONSOLE IDLE";
            consoleHeader.className = 'panel-header';
        }

        activeTaskName.textContent = "NONE";
        startBootstrapBtn.disabled = false;
        runValidateBtn.disabled = false;
        runHealBtn.disabled = false;
        stopTaskBtn.classList.add('hidden');

        document.querySelectorAll('.btn-deploy-model').forEach(b => b.disabled = false);
    }

    // --- 8b. Node Self-Assessment (boot / update / stay-in-RAM) ---
    let auditLoaded = false;
    const AUDIT_SECTIONS = [
        ['node', ['hostname', 'mac', 'kernel', 'cpu', 'ram_mb', 'control_plane_ip']],
        ['storage', ['target_disk', 'root_partition']],
        ['os', ['installed_version', 'target_version', 'pretty_name']],
        ['golden_image', ['kernel', 'size_bytes', 'has_command_deck', 'has_ansible_playbooks', 'has_recovery_scripts']],
        ['capabilities', ['command_deck', 'ansible', 'recovery_scripts', 'kexec', 'smartctl', 'unsquashfs']],
        ['cluster', ['api_reachable', 'nomad_reachable', 'nomad_nodes_ready', 'nomad_nodes_total', 'boot_action']],
    ];

    const VERDICT_LABELS = {
        BOOT_CORE: 'BOOT CORE OS',
        UPDATE_CORE: 'UPDATE CORE OS',
        STAY_IN_RAM: 'STAY IN RAM',
    };

    function auditCell(value) {
        if (value === undefined || value === null || value === '') return '—';
        if (typeof value === 'boolean') return value ? 'YES' : 'NO';
        if (Array.isArray(value)) return value.length ? value.join(', ') : 'NONE';
        if (typeof value === 'object') return JSON.stringify(value);
        return String(value);
    }

    function renderAudit(report) {
        if (!report || report.error) {
            auditVerdictBadge.textContent = 'AUDIT UNAVAILABLE';
            auditVerdictBadge.className = 'audit-verdict-badge audit-verdict-error';
            auditVerdictReason.textContent = (report && report.error) || 'No audit report.';
            auditGrid.innerHTML = '';
            auditTableWrap.hidden = true;
            return;
        }

        const verdict = report.verdict || 'UNKNOWN';
        auditVerdictBadge.textContent = VERDICT_LABELS[verdict] || verdict;
        auditVerdictBadge.className = `audit-verdict-badge audit-verdict-${verdict.toLowerCase()}`;
        auditVerdictReason.textContent = report.verdict_reason || '';

        // Summary tiles: the numbers an operator acts on.
        const drivers = report.drivers || {};
        const cluster = report.cluster || {};
        const tiles = [
            ['NODE', report.node ? report.node.hostname : '—'],
            ['MODE', report.boot_mode && report.boot_mode.running_in_ram ? 'RAMOS (RAM)' : 'CORE OS'],
            ['CORE VER', (report.os && report.os.installed_version) || 'none'],
            ['TARGET VER', (report.os && report.os.target_version) || 'unknown'],
            ['DRIVERS OK', (drivers.ok || []).length],
            ['DRIVERS MISS', (drivers.missing || []).length],
            ['NOMAD READY', `${cluster.nomad_nodes_ready || 0}/${cluster.nomad_nodes_total || 0}`],
            ['DISKS', (report.storage && report.storage.disks || []).length],
        ];
        auditGrid.innerHTML = tiles.map(([label, value]) => `
            <div class="audit-tile">
                <div class="audit-tile-label">${label}</div>
                <div class="audit-tile-value">${auditCell(value)}</div>
            </div>`).join('');

        // Full detail table.
        const rows = [];
        AUDIT_SECTIONS.forEach(([section, fields]) => {
            const bucket = report[section] || {};
            fields.forEach((field) => {
                rows.push(`<tr><td>${section.toUpperCase()}</td><td>${field}</td><td>${auditCell(bucket[field])}</td></tr>`);
            });
        });
        auditTableBody.innerHTML = rows.join('');
        auditTableWrap.hidden = false;
    }

    async function runNodeAudit(force) {
        runAuditBtn.disabled = true;
        runAuditBtn.textContent = 'AUDITING…';
        auditVerdictReason.textContent = 'Probing hardware, drivers and golden image…';
        try {
            const url = force ? '/api/node-audit?refresh=1' : '/api/node-audit';
            const response = await fetch(url);
            const report = await response.json();
            renderAudit(report);
            writeToTerminal(`\n[AUDIT] verdict=${report.verdict || 'unknown'} — ${report.verdict_reason || report.error || ''}\n`);
        } catch (e) {
            renderAudit({ error: e.message });
            writeToTerminal(`\n[!] Node audit failed: ${e.message}\n`);
        } finally {
            runAuditBtn.disabled = false;
            runAuditBtn.textContent = 'RUN AUDIT';
        }
    }

    // --- 9. Control Bindings ---
    startBootstrapBtn.addEventListener('click', () => {
        const role = nodeRoleSelect.value;
        const user = sshUserInput.value.trim() || 'pipecatapp';
        const controllerIp = controllerIpInput.value.trim();
        const tags = ansibleTagsInput.value.trim();

        if (role === 'worker' && !controllerIp) {
            writeToTerminal("\n[!] WORKER ROLE REQUIRES A VALID CONTROLLER IP ADDRESS. PROVISIONING HALTED.\n");
            return;
        }

        const params = { role, user, tags };
        if (role === 'worker') params.controller_ip = controllerIp;

        triggerTask('bootstrap', params, `BOOTSTRAP ROLE: ${role.toUpperCase()}`);
    });

    runValidateBtn.addEventListener('click', () => {
        triggerTask('validate', {}, 'CLUSTER VALIDATION');
    });

    runHealBtn.addEventListener('click', () => {
        triggerTask('heal', {}, 'CLUSTER SELF-HEALING');
    });

    runAuditBtn.addEventListener('click', () => { runNodeAudit(true); });

    stopTaskBtn.addEventListener('click', async () => {
        try {
            writeToTerminal("\n>>> SIGNAL SENT: TERMINATING CURRENT TASK...\n");
            const response = await fetch('/api/stop', { method: 'POST' });
            if (response.ok) {
                writeToTerminal("[!] Task stopped by user request.\n");
            }
        } catch (e) {
            writeToTerminal(`\nError stopping task: ${e.message}\n`);
        }
    });

    // --- 10. Switch to KDE Plasma Desktop (Exit Kiosk) ---
    exitDeckBtn.addEventListener('click', async () => {
        if (confirm("Are you sure you want to shut down CommandDeck and switch to the standard KDE Plasma Desktop?")) {
            // Apply visual fadeout effect to CRT screen
            document.body.style.transition = 'all 1s ease';
            document.body.style.opacity = '0';
            document.body.style.transform = 'scale(0.95)';

            writeToTerminal("\n>>> INITIATING DECK SHUTDOWN. SWAPPING compositors...\n");

            try {
                await fetch('/api/exit', { method: 'POST' });
            } catch (e) {
                console.error("Exit API request failed:", e);
                // Try immediate exit anyway
                window.close();
            }
        }
    });

    // --- 11. Initial On-Load Sequence ---
    loadModels();

    fetch('/api/info')
        .then(res => res.json())
        .then(infoData => {
            if (infoData.ip_address) {
                document.getElementById('ip-address').innerText = infoData.ip_address;
            }
        })
        .catch(err => console.error("Failed to fetch IP info:", err));

    // Check initial status in case we page refreshed and something is running
    fetch('/api/status')
        .then(res => res.json())
        .then(statusData => {
            if (statusData.status === 'running') {
                setSystemStatusActive("RUNNING BACKGROUND TASK");
                startLogPolling();
            }
        })
        .catch(console.error);

    // --- 12. Dynamic Ouroboros Webring Resolution (Cross-Port) ---
    try {
        const host = window.location.hostname || '127.0.0.1';
        const base8000 = `http://${host}:8000`;
        const fromParam = encodeURIComponent(`http://${host}:8085/`);

        const prevBtn = document.getElementById('webring-prev-btn');
        const randomBtn = document.getElementById('webring-random-btn');
        const nextBtn = document.getElementById('webring-next-btn');

        if (prevBtn) prevBtn.href = `${base8000}/webring/prev?from=${fromParam}`;
        if (randomBtn) randomBtn.href = `${base8000}/webring/random`;
        if (nextBtn) nextBtn.href = `${base8000}/webring/next?from=${fromParam}`;
    } catch (e) {
        console.error("Error setting webring dynamic URLs:", e);
    }

    // Global Context Switching via Ctrl+1..5
    document.addEventListener('keydown', (e) => {
        if (e.ctrlKey && !e.altKey && !e.shiftKey && e.key >= '1' && e.key <= '5') {
            e.preventDefault();
            const host = window.location.hostname || '127.0.0.1';
            const base8000 = `http://${host}:8000`;
            const targets = {
                '1': `${base8000}/`,
                '2': `${base8000}/workflow`,
                '3': `${base8000}/monitor`,
                '4': `${base8000}/cluster`,
                '5': `${base8000}/cluster_viz`
            };
            window.location.href = targets[e.key];
        }
    });
});
