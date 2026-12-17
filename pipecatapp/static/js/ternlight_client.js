/**
 * Ternlight Client for Pipecat App Mission Control
 * Connects to Mission Control's /api/docs/* endpoints backed by real cluster docs
 * (and Ternlight 7MB microservice when online).
 */

class TernlightClient {
    constructor(serviceUrl = null) {
        this.serviceUrl = (serviceUrl || window.location.origin).replace(/\/+$/, '');
        this.isLoaded = false;
        this.status = null;
        this.engine = 'unknown';
        this.ternlightOnline = false;
    }

    async init(headers = {}) {
        try {
            const resp = await fetch(`${this.serviceUrl}/api/docs/status`, {
                headers: { ...headers }
            });
            if (!resp.ok) {
                this.isLoaded = false;
                return false;
            }
            const data = await resp.json();
            this.status = data;
            this.engine = data.engine || 'bm25-local';
            this.ternlightOnline = Boolean(data.ternlight_service_online);
            this.isLoaded = true;
            return true;
        } catch (e) {
            console.warn('Docs search status endpoint unreachable:', e);
            this.isLoaded = false;
            return false;
        }
    }

    async search(query, documents = null, topK = 8, headers = {}) {
        try {
            const response = await fetch(`${this.serviceUrl}/api/docs/search`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    ...headers
                },
                body: JSON.stringify({ query, top_k: topK })
            });
            if (!response.ok) {
                const errText = await response.text();
                throw new Error(`HTTP ${response.status}: ${errText}`);
            }
            const data = await response.json();
            this.engine = data.engine || this.engine;
            this.ternlightOnline = Boolean(data.ternlight_service_online);
            this.isLoaded = true;
            return data;
        } catch (e) {
            if (Array.isArray(documents)) {
                const q = String(query || '').toLowerCase();
                const matched = documents
                    .filter(doc => {
                        const content = typeof doc === 'string' ? doc : (doc.content || '');
                        return content.toLowerCase().includes(q);
                    })
                    .slice(0, topK)
                    .map(doc => (typeof doc === 'string' ? { content: doc } : doc));
                return {
                    query,
                    engine: 'client-fallback',
                    ternlight_service_online: false,
                    results: matched
                };
            }
            throw e;
        }
    }
}

// Export for use in other scripts
window.TernlightClient = TernlightClient;
