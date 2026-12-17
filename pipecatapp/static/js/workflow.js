document.addEventListener('DOMContentLoaded', async function () {
    const cyContainer = document.getElementById('cy');
    if (typeof cytoscape === 'undefined') {
        if (cyContainer) {
            cyContainer.innerHTML = '<div style="padding: 24px; color: #ff7b72; font-family: monospace;">Execution graph renderer failed to load (Cytoscape unavailable). Check CSP or network connectivity.</div>';
        }
        return;
    }

    const cy = cytoscape({
        container: cyContainer,
        style: [
            {
                selector: 'node',
                style: {
                    'shape': 'round-rectangle',
                    'width': 'label',
                    'height': 'label',
                    'padding': '12px',
                    'background-color': '#21262d',
                    'border-color': '#58a6ff',
                    'border-width': 2,
                    'label': 'data(label)',
                    'text-wrap': 'wrap',
                    'text-valign': 'center',
                    'text-halign': 'center',
                    'font-size': '13px',
                    'color': '#f0f6fc',
                    'text-outline-width': 0
                }
            },
            {
                selector: 'edge',
                style: {
                    'width': 2.5,
                    'line-color': '#8b949e',
                    'target-arrow-color': '#8b949e',
                    'target-arrow-shape': 'triangle',
                    'curve-style': 'bezier'
                }
            },
            {
                selector: '.executed',
                style: {
                    'background-color': '#1f6f3c',
                    'border-color': '#3fb950',
                    'line-color': '#3fb950',
                    'target-arrow-color': '#3fb950'
                }
            },
            {
                selector: '.gated',
                style: {
                    'background-color': '#6e5000',
                    'border-color': '#ffc107',
                    'border-width': 2,
                    'border-style': 'solid'
                }
            },
            {
                selector: '.failed',
                style: {
                    'background-color': '#7a1f28',
                    'border-color': '#f85149',
                    'line-color': '#f85149',
                    'target-arrow-color': '#f85149'
                }
            }
        ],
        layout: {
            name: 'preset',
            fit: true,
            padding: 50
        }
    });
    window.cy = cy;

    const approvalContainer = document.getElementById('approval-container');
    const historyList = document.getElementById('history-list');
    const viewTitle = document.getElementById('view-title');
    const nodeModal = document.getElementById('nodeModal');
    const nodeOutputContent = document.getElementById('node-output-content');
    const closeModalSpan = document.getElementsByClassName("close")[0];

    let isLive = true;
    let pollingInterval = null;
    let currentWorkflowDefinition = null;
    let currentNodeOutputs = {};
    let lastExecutedNodeIdsSignature = "";

    // --- Workflow Loading and Rendering ---

    async function loadWorkflowDefinition(workflowName) {
        if (currentWorkflowDefinition && currentWorkflowDefinition.name === workflowName) {
            return; // Already loaded
        }

        try {
            // Assuming workflowName corresponds to a file in workflows/ dir, accessible via API
            // The API might expect just the filename.
            const headers = {};
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;
            const response = await fetch(`/api/workflows/definition/${workflowName}`, { headers });
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const workflow = await response.json();
            currentWorkflowDefinition = { name: workflowName, ...workflow };
            renderGraph(workflow);
        } catch (error) {
            console.error('Error loading workflow definition:', error);
            // Fallback to default if not found
             if (workflowName !== 'default_agent_loop.yaml') {
                 console.log("Falling back to default_agent_loop.yaml");
                 await loadWorkflowDefinition('default_agent_loop.yaml');
             }
        }
    }

    function renderGraph(workflow) {
        lastExecutedNodeIdsSignature = ""; // Reset optimization cache
        cy.elements().remove(); // Clear existing graph

        // Add executable nodes (skip visual-only scope/group containers)
        const validNodes = (workflow.nodes || []).filter(n => n.type !== 'scope' && n.type !== 'group');
        validNodes.forEach(node => {
            const nodeDef = {
                group: 'nodes',
                data: {
                    id: node.id,
                    label: node.type ? `${node.id}\n(${node.type})` : node.id,
                    nodeType: node.type || ''
                }
            };
            if (node.position && typeof node.position.x === 'number' && typeof node.position.y === 'number') {
                nodeDef.position = { x: node.position.x, y: node.position.y };
            }
            cy.add(nodeDef);
        });

        // Add edges (deduplicated by unique source/target/slot id)
        const addUniqueEdge = (source, target, suffix) => {
            const edgeId = `${source}->${target}:${suffix}`;
            if (cy.getElementById(source).length && cy.getElementById(target).length && !cy.getElementById(edgeId).length) {
                cy.add({
                    group: 'edges',
                    data: { id: edgeId, source, target }
                });
            }
        };

        validNodes.forEach(node => {
            if (node.inputs) {
                node.inputs.forEach((input, idx) => {
                    if (input.connection) {
                        addUniqueEdge(
                            input.connection.from_node,
                            node.id,
                            `${input.connection.from_output || idx}->${input.name || idx}`
                        );
                    }
                     // Handle nested inputs
                    if (input.value && typeof input.value === 'object') {
                        const findConnections = (obj, targetNodeId) => {
                            for (const key in obj) {
                                if (obj.hasOwnProperty(key)) {
                                    const value = obj[key];
                                    if (value && typeof value === 'object') {
                                        if (value.connection) {
                                            addUniqueEdge(
                                                value.connection.from_node,
                                                targetNodeId,
                                                `${value.connection.from_output || key}->${key}`
                                            );
                                        }
                                        findConnections(value, targetNodeId);
                                    }
                                }
                            }
                        };
                        findConnections(input.value, node.id);
                    }
                });
            }
        });

        const hasPresetPositions = validNodes.length > 0 && validNodes.every(
            n => n.position && typeof n.position.x === 'number' && typeof n.position.y === 'number'
        );
        cy.layout(
            hasPresetPositions
                ? { name: 'preset', fit: true, padding: 50 }
                : { name: 'cose', fit: true, padding: 40 }
        ).run();
    }

    function updateGraphState(nodeOutputs) {
        currentNodeOutputs = nodeOutputs;
        const executedNodeIds = Object.keys(nodeOutputs);

        // Bolt ⚡ Optimization: Memoize graph updates to prevent unnecessary re-renders
        const signature = JSON.stringify(executedNodeIds.sort());
        if (signature === lastExecutedNodeIdsSignature) {
            return;
        }
        lastExecutedNodeIdsSignature = signature;

        cy.nodes().removeClass('executed gated failed');

        executedNodeIds.forEach(nodeId => {
            cy.getElementById(nodeId).addClass('executed');
        });

        // Handling gate nodes or failures would go here if specific metadata is available
    }

    // --- Modal Logic ---

    let lastFocusedElement = null;

    function openModal() {
        lastFocusedElement = document.activeElement;
        nodeModal.style.display = "block";
        // Focus the close button for accessibility
        closeModalSpan.focus();
    }

    function closeModal() {
        nodeModal.style.display = "none";
        if (lastFocusedElement) {
            lastFocusedElement.focus();
        }
    }

    cy.on('tap', 'node', function(evt){
        const node = evt.target;
        const nodeId = node.id();
        const output = currentNodeOutputs[nodeId];
        const modalTitleEl = document.getElementById('modal-title');

        if (output !== undefined) {
            if (modalTitleEl) modalTitleEl.textContent = `Node Output: ${nodeId}`;
            nodeOutputContent.textContent = JSON.stringify(output, null, 2);
            openModal();
            return;
        }

        const nodeDef = currentWorkflowDefinition && Array.isArray(currentWorkflowDefinition.nodes)
            ? currentWorkflowDefinition.nodes.find(n => n.id === nodeId)
            : null;
        if (nodeDef) {
            if (modalTitleEl) modalTitleEl.textContent = `Node Config: ${nodeId} (Idle)`;
            nodeOutputContent.textContent = JSON.stringify({
                id: nodeDef.id,
                type: nodeDef.type,
                model_tier: nodeDef.model_tier,
                inputs: nodeDef.inputs,
                config: nodeDef.config,
            }, null, 2);
            openModal();
        }
    });

    closeModalSpan.onclick = closeModal;

    window.onclick = function(event) {
        if (event.target == nodeModal) {
             closeModal();
        }
    }

    // Palette UX: Trap focus inside modal
    nodeModal.addEventListener('keydown', function(e) {
        if (nodeModal.style.display !== 'block') return;

        if (e.key === 'Escape') {
            closeModal();
        } else if (e.key === 'Tab') {
            // Focusable elements inside modal: close button and pre content
            const focusableElements = nodeModal.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
            const firstElement = focusableElements[0];
            const lastElement = focusableElements[focusableElements.length - 1];

            if (e.shiftKey) { /* Shift + Tab */
                if (document.activeElement === firstElement) {
                    lastElement.focus();
                    e.preventDefault();
                }
            } else { /* Tab */
                if (document.activeElement === lastElement) {
                    firstElement.focus();
                    e.preventDefault();
                }
            }
        }
    });

    // Palette UX: Copy to Clipboard
    const copyBtn = document.getElementById('copy-node-output');
    if (copyBtn) {
        copyBtn.addEventListener('click', async () => {
            const text = nodeOutputContent.textContent;
            try {
                await navigator.clipboard.writeText(text);

                // Visual Feedback
                const originalHTML = copyBtn.innerHTML;
                copyBtn.classList.add('success');
                // Checkmark icon
                copyBtn.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>';
                copyBtn.setAttribute('aria-label', 'Copied!');

                setTimeout(() => {
                    copyBtn.classList.remove('success');
                    copyBtn.innerHTML = originalHTML;
                    copyBtn.setAttribute('aria-label', 'Copy output to clipboard');
                }, 2000);
            } catch (err) {
                console.error('Failed to copy!', err);
            }
        });
    }

    // --- History Logic ---

    async function fetchHistory() {
        const btn = document.getElementById('refresh-history-btn');
        // Store original content to restore later (includes SVG)
        // If we haven't stored it yet, do so.
        if (!btn.dataset.originalContent) {
            btn.dataset.originalContent = btn.innerHTML;
        }

        try {
            btn.disabled = true;
            btn.classList.add('loading');
            btn.innerHTML = '<span class="spinner"></span> Refreshing...';

            // Palette UX: Show loading state in the list
            historyList.innerHTML = '<div class="empty-state">Loading history...</div>';

            const headers = {};
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;
            const response = await fetch('/api/workflows/history?limit=50', { headers });
            if (response.ok) {
                const history = await response.json();
                renderHistoryList(history);
            } else {
                 // Palette UX: Handle server errors (e.g. 500)
                 historyList.innerHTML = '<div class="error-state">Failed to load history.</div>';
            }
        } catch (error) {
            console.error('Error fetching history:', error);
            // Palette UX: Show error state in the list
            historyList.innerHTML = '<div class="error-state">Connection failed. Please try again.</div>';
        } finally {
            btn.disabled = false;
            btn.classList.remove('loading');
            if (btn.dataset.originalContent) {
                btn.innerHTML = btn.dataset.originalContent;
            }
        }
    }

    function renderHistoryList(history) {
        historyList.innerHTML = '';

        // Palette UX: Empty State
        if (history.length === 0) {
            historyList.innerHTML = '<div class="empty-state">No workflow runs found.</div>';
            return;
        }

        history.forEach(run => {
            const li = document.createElement('li');
            li.className = 'history-item';
            li.dataset.runId = run.id; // Add data attribute for easier selection
            li.tabIndex = 0; // Accessibility
            li.setAttribute('role', 'option'); // Accessibility
            li.setAttribute('aria-selected', 'false'); // Accessibility

            const date = new Date(run.start_time * 1000).toLocaleString();
            li.innerHTML = `
                <div><strong>${run.workflow_name}</strong></div>
                <div class="history-meta">
                    ${date}<br>
                    Status: <span class="status-${run.status.toLowerCase()}">${run.status}</span>
                </div>
            `;

            const handleLoad = () => loadHistoricalRun(run.id);
            li.onclick = handleLoad;

            // Accessibility: Keyboard support
            li.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    handleLoad();
                }
            });

            historyList.appendChild(li);
        });
    }

    async function loadHistoricalRun(runId) {
        stopPolling();
        isLive = false;
        viewTitle.textContent = `Workflow Visualization (Run: ${runId})`;
        document.querySelectorAll('.history-item').forEach(el => {
            el.classList.remove('active');
            el.setAttribute('aria-selected', 'false'); // Accessibility
            if (el.dataset.runId === runId) {
                el.classList.add('active');
                el.setAttribute('aria-selected', 'true'); // Accessibility
            }
        });

        try {
            const headers = {};
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;
            const response = await fetch(`/api/workflows/history/${runId}`, { headers });
            if (response.ok) {
                const runData = await response.json();
                // Ensure correct workflow definition is loaded
                await loadWorkflowDefinition(runData.workflow_name);

                // Extract node outputs from final_state
                const nodeOutputs = runData.final_state.node_outputs || {};
                updateGraphState(nodeOutputs);
            }
        } catch (error) {
            console.error('Error loading historical run:', error);
        }
    }

    // --- Live Mode Logic ---

    async function pollActiveWorkflows() {
        const graphTab = document.getElementById('tab-graph');
        if (document.hidden || (graphTab && graphTab.style.display === 'none')) {
            return;
        }
        try {
            const headers = {};
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;
            const activeResponse = await fetch('/api/workflows/active', { headers });
            if (!activeResponse.ok) {
                return;
            }
            const activeWorkflows = await activeResponse.json();
            const workflowIds = Object.keys(activeWorkflows);

            const expertRouteEl = document.getElementById('hud-expert-route');
            const agentStateEl = document.getElementById('hud-agent-state');
            const powerStateEl = document.getElementById('hud-power-state');

            if (workflowIds.length > 0) {
                // Focus on the first active workflow
                const requestId = workflowIds[0];
                const activeState = activeWorkflows[requestId];

                // Extract active expert route from outputs
                let activeRoute = "BALANCED_LLM";
                if (activeState.node_outputs) {
                    for (const [nodeId, output] of Object.entries(activeState.node_outputs)) {
                        if (nodeId.toLowerCase().includes('router') || nodeId.toLowerCase().includes('expert')) {
                            activeRoute = output.expert_name || output.model || nodeId;
                            break;
                        }
                    }
                }

                if (expertRouteEl) {
                    expertRouteEl.textContent = activeRoute.replace("Node", "").toUpperCase();
                    expertRouteEl.style.color = "#ff9900";
                }
                if (agentStateEl) {
                    agentStateEl.textContent = "ONLINE (ACTIVE)";
                    agentStateEl.style.color = "#00ff00";
                }
                if (powerStateEl) {
                    powerStateEl.textContent = "ONLINE (100%)";
                    powerStateEl.style.color = "#00ff00";
                }

                // Assuming default workflow for active ones for now, or fetch if state has name
                // Ideally activeState should include workflow_name
                // For now, assume default_agent_loop.yaml if not specified
                await loadWorkflowDefinition('default_agent_loop.yaml');

                updateGraphState(activeState.node_outputs);

                // Check for gates
                const executedNodeIds = Object.keys(activeState.node_outputs);
                const lastNodeId = executedNodeIds[executedNodeIds.length - 1];
                // Simple heuristic: if last executed node is a GateNode, it might be waiting
                // Better would be to have explicit "status" in activeState
                 const lastNodeDef = currentWorkflowDefinition.nodes.find(n => n.id === lastNodeId);

                if (lastNodeDef && lastNodeDef.type === 'GateNode') {
                     cy.getElementById(lastNodeId).addClass('gated');
                     if (approvalContainer.innerHTML === '') {
                        // Palette UX: Enhanced Approve Button with Icon and Accessibility
                        approvalContainer.innerHTML = `
                            <button id="approve-btn" data-request-id="${requestId}" aria-label="Approve pending request ${requestId}">
                                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right: 5px; vertical-align: text-bottom;">
                                    <polyline points="20 6 9 17 4 12"></polyline>
                                </svg>
                                Approve
                            </button>`;

                        document.getElementById('approve-btn').addEventListener('click', async (e) => {
                            const btn = e.currentTarget;
                            const reqId = btn.dataset.requestId;

                            // Palette UX: Loading State
                            btn.disabled = true;
                            const originalContent = btn.innerHTML;
                            btn.innerHTML = '<span class="spinner" style="margin-right: 5px; border-color: currentColor; border-right-color: transparent;"></span> Approving...';

                            try {
                                await fetch('/api/gate/approve', {
                                    method: 'POST',
                                    headers: {'Content-Type': 'application/json', 'Authorization': `Bearer ${localStorage.getItem('api_key') || ''}`},
                                    body: JSON.stringify({ request_id: reqId })
                                });
                            } catch (error) {
                                console.error('Approval failed:', error);
                                btn.disabled = false;
                                btn.innerHTML = originalContent; // Revert on error
                                return;
                            }
                            approvalContainer.innerHTML = '';
                        });
                     }
                } else {
                    approvalContainer.innerHTML = '';
                }

            } else {
                 // No active workflow
                 if (expertRouteEl) {
                    expertRouteEl.textContent = "NONE";
                    expertRouteEl.style.color = "#8b949e";
                 }
                 if (agentStateEl) {
                    agentStateEl.textContent = "STANDBY";
                    agentStateEl.style.color = "#ffaa00";
                 }
                 if (powerStateEl) {
                    powerStateEl.textContent = "SLEEP (IDLE)";
                    powerStateEl.style.color = "#ffaa00";
                 }
            }
        } catch (error) {
            console.error('Error polling active workflows:', error);
        }
    }

    function togglePolling() {
        if (pollingInterval) {
            stopPolling();
        } else {
            startPolling();
        }
    }

    function startPolling() {
        if (!pollingInterval) {
            pollingInterval = setInterval(pollActiveWorkflows, 2000);
            viewTitle.textContent = "Workflow Visualization (Live)";

            const btn = document.getElementById('live-btn');
            if (btn) {
                btn.textContent = "Stop Live View";
                btn.setAttribute('aria-pressed', 'true');
                btn.classList.remove('live-paused');
                btn.classList.add('live-active');
            }

            isLive = true;
            approvalContainer.innerHTML = '';
            // Load default immediately
            loadWorkflowDefinition('default_agent_loop.yaml');
        }
    }

    function stopPolling() {
        if (pollingInterval) {
            clearInterval(pollingInterval);
            pollingInterval = null;

            const btn = document.getElementById('live-btn');
            if (btn) {
                btn.textContent = "Resume Live View";
                btn.setAttribute('aria-pressed', 'false');
                btn.classList.remove('live-active');
                btn.classList.add('live-paused');
            }
        }
    }

    // --- Personality Logic ---

    async function fetchPersonality() {
        try {
            const headers = {};
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;
            const response = await fetch('/api/personality', { headers });
            if (response.ok) {
                const data = await response.json();
                if (data.available === false || (typeof data.status === 'string' && data.status.trim().startsWith('Error'))) {
                    document.getElementById('assistant-vector').value = 0;
                    document.getElementById('assistant-value').textContent = 0;
                    document.getElementById('creative-vector').value = 0;
                    document.getElementById('creative-value').textContent = 0;
                    document.getElementById('personality-status').textContent = "Control vectors offline (standby)";
                    return;
                }
                try {
                    // status is likely a JSON string representing the current config
                    const configStr = data.status.replace("Current configuration: ", "");
                    const config = JSON.parse(configStr);

                    let assistantVal = 0;
                    let creativeVal = 0;

                    config.forEach(item => {
                        if (item.fname && item.fname.includes("assistant.gguf")) {
                            assistantVal = item.strength;
                        } else if (item.fname && item.fname.includes("creative.gguf")) {
                            creativeVal = item.strength;
                        }
                    });

                    document.getElementById('assistant-vector').value = assistantVal;
                    document.getElementById('assistant-value').textContent = assistantVal;
                    document.getElementById('creative-vector').value = creativeVal;
                    document.getElementById('creative-value').textContent = creativeVal;

                    document.getElementById('personality-status').textContent = "Loaded current personality.";
                } catch (e) {
                    document.getElementById('personality-status').textContent = "Failed to parse personality state.";
                }
            }
        } catch (error) {
            console.error('Error fetching personality:', error);
            document.getElementById('personality-status').textContent = "Connection failed.";
        }
    }

    async function setPersonality(name, strength) {
        document.getElementById('personality-status').textContent = `Setting ${name}...`;
        try {
            const headers = { 'Content-Type': 'application/json' };
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;

            const response = await fetch('/api/personality', {
                method: 'POST',
                headers: headers,
                body: JSON.stringify({ name: name, strength: parseFloat(strength) })
            });

            if (response.ok) {
                const data = await response.json();
                document.getElementById('personality-status').textContent = "Personality updated.";
            } else {
                document.getElementById('personality-status').textContent = "Failed to update.";
            }
        } catch (error) {
             console.error('Error setting personality:', error);
             document.getElementById('personality-status').textContent = "Connection failed.";
        }
    }

    async function resetPersonality() {
        document.getElementById('personality-status').textContent = "Resetting...";
        try {
            const headers = {};
            const apiKey = localStorage.getItem('api_key');
            if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;

            const response = await fetch('/api/personality', {
                method: 'DELETE',
                headers: headers
            });

            if (response.ok) {
                document.getElementById('assistant-vector').value = 0;
                document.getElementById('assistant-value').textContent = 0;
                document.getElementById('creative-vector').value = 0;
                document.getElementById('creative-value').textContent = 0;
                document.getElementById('personality-status').textContent = "Personality reset.";
            } else {
                 document.getElementById('personality-status').textContent = "Failed to reset.";
            }
        } catch (error) {
            console.error('Error resetting personality:', error);
            document.getElementById('personality-status').textContent = "Connection failed.";
        }
    }

    let debounceTimers = {};
    function handleSliderChange(e) {
        const name = e.target.name;
        const value = e.target.value;
        document.getElementById(`${name}-value`).textContent = value;

        if (debounceTimers[name]) {
            clearTimeout(debounceTimers[name]);
        }
        debounceTimers[name] = setTimeout(() => {
            setPersonality(name, value);
        }, 500); // Debounce
    }


    // --- Initialization ---

    document.getElementById('live-btn').addEventListener('click', togglePolling);
    document.getElementById('refresh-history-btn').addEventListener('click', fetchHistory);

    const assistantSlider = document.getElementById('assistant-vector');
    if (assistantSlider) assistantSlider.addEventListener('input', handleSliderChange);

    const creativeSlider = document.getElementById('creative-vector');
    if (creativeSlider) creativeSlider.addEventListener('input', handleSliderChange);

    const resetBtn = document.getElementById('reset-personality-btn');
    if (resetBtn) resetBtn.addEventListener('click', resetPersonality);


    // Initial load
    await loadWorkflowDefinition('default_agent_loop.yaml');
    startPolling();
    fetchHistory();
    if (assistantSlider) fetchPersonality();

    // Global Context Switching via Ctrl+1..5
    document.addEventListener('keydown', (e) => {
        if (e.ctrlKey && !e.altKey && !e.shiftKey && e.key >= '1' && e.key <= '5') {
            e.preventDefault();
            const targets = {
                '1': '/',
                '2': '/workflow',
                '3': '/monitor',
                '4': '/cluster',
                '5': '/cluster_viz'
            };
            window.location.href = targets[e.key];
        }
    });
});
