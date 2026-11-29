(() => {
  for (const canvas of document.querySelectorAll('.demo-canvas')) {
    initializeCanvas(canvas);
  }

  function initializeCanvas(canvas) {
    const board = canvas.querySelector('.demo-board');
    const wires = canvas.querySelector('.demo-wires');
    const status = canvas.querySelector('.demo-status');
    const resetButton = canvas.querySelector('.demo-reset-icon');
    if (!board || !wires || !status) return;

    const initialConnections = (board.dataset.connections || '')
      .split(',')
      .filter(Boolean)
      .map((pair, index) => {
        const [source, target] = pair.split('>');
        return { id: `initial-${index}`, source, target };
      });
    const nodes = [...board.querySelectorAll('.demo-node')];
    const initialPositions = new Map(nodes.map((node) => [
      node.dataset.nodeId,
      { left: node.style.left, top: node.style.top },
    ]));
    const names = Object.fromEntries(nodes.map((node) => [
      node.dataset.nodeId,
      node.querySelector('.demo-node-copy strong')?.textContent.trim() || node.dataset.nodeId,
    ]));
    let connections = initialConnections.map((connection) => ({ ...connection }));
    let selectedOutput = null;
    let drag = null;
    let wireDrag = null;
    let suppressPortClick = false;
    let connectionNumber = initialConnections.length;

    const nodeFor = (id) => board.querySelector(`[data-node-id="${id}"]`);
    const portFor = (id, side) => nodeFor(id)?.querySelector(`.demo-port-${side}`);
    const announce = (message) => { status.textContent = message; };

    function removeConnection(id) {
      const connection = connections.find((item) => item.id === id);
      if (!connection) return;
      connections = connections.filter((item) => item.id !== id);
      announce(`Disconnected ${names[connection.source]} from ${names[connection.target]}.`);
      render();
    }

    function connect(source, target) {
      if (!source || !target || source === target) {
        announce('Choose an input on a different node.');
        return false;
      }
      if (connections.some((item) => item.source === source && item.target === target)) {
        announce('Those nodes are already connected. Click the wire to disconnect it.');
        return false;
      }
      connections.push({ id: `connection-${connectionNumber++}`, source, target });
      announce(`Connected ${names[source]} to ${names[target]}.`);
      return true;
    }

    function renderWires() {
      const bounds = board.getBoundingClientRect();
      if (!bounds.width || !bounds.height) return;
      wires.setAttribute('viewBox', `0 0 ${bounds.width} ${bounds.height}`);
      wires.replaceChildren();

      for (const connection of connections) {
        const output = portFor(connection.source, 'out');
        const input = portFor(connection.target, 'in');
        if (!output || !input) continue;
        const outBox = output.getBoundingClientRect();
        const inBox = input.getBoundingClientRect();
        const x1 = outBox.right - bounds.left;
        const y1 = outBox.top + outBox.height / 2 - bounds.top;
        const x2 = inBox.left - bounds.left;
        const y2 = inBox.top + inBox.height / 2 - bounds.top;
        const bend = Math.max(34, Math.abs(x2 - x1) * 0.42);
        const path = `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;

        const visible = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        visible.setAttribute('d', path);
        visible.setAttribute('class', 'demo-wire');
        const hit = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        hit.setAttribute('d', path);
        hit.setAttribute('class', 'demo-wire-hit');
        hit.setAttribute('aria-label', `Disconnect ${names[connection.source]} from ${names[connection.target]}`);
        hit.setAttribute('role', 'button');
        hit.setAttribute('tabindex', '0');
        hit.addEventListener('click', () => removeConnection(connection.id));
        hit.addEventListener('keydown', (event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            removeConnection(connection.id);
          }
        });
        wires.append(visible, hit);
      }

      if (wireDrag?.current) {
        const output = portFor(wireDrag.source, 'out');
        if (output) {
          const outBox = output.getBoundingClientRect();
          const x1 = outBox.right - bounds.left;
          const y1 = outBox.top + outBox.height / 2 - bounds.top;
          const x2 = wireDrag.current.x - bounds.left;
          const y2 = wireDrag.current.y - bounds.top;
          const bend = Math.max(34, Math.abs(x2 - x1) * 0.42);
          const preview = document.createElementNS('http://www.w3.org/2000/svg', 'path');
          preview.setAttribute('d', `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`);
          preview.setAttribute('class', 'demo-wire-preview');
          wires.append(preview);
        }
      }
    }

    function render() {
      for (const port of board.querySelectorAll('.demo-port-out')) {
        const armed = selectedOutput === port.closest('[data-node-id]')?.dataset.nodeId;
        port.classList.toggle('is-armed', armed);
        port.setAttribute('aria-pressed', String(armed));
      }
      renderWires();
    }

    board.addEventListener('click', (event) => {
      if (suppressPortClick) {
        suppressPortClick = false;
        return;
      }
      const port = event.target.closest('.demo-port');
      if (!port) return;
      const nodeId = port.closest('[data-node-id]')?.dataset.nodeId;
      if (!nodeId) return;

      if (port.dataset.port === 'out') {
        selectedOutput = selectedOutput === nodeId ? null : nodeId;
        announce(selectedOutput
          ? `Output selected from ${names[selectedOutput]}. Now choose an input port.`
          : 'Output selection cleared.');
        render();
        return;
      }

      if (!selectedOutput) {
        announce('Choose an output port first, then choose an input port.');
        return;
      }
      connect(selectedOutput, nodeId);
      selectedOutput = null;
      render();
    });

    for (const output of board.querySelectorAll('.demo-port-out')) {
      output.addEventListener('pointerdown', (event) => {
        if (event.button !== 0) return;
        wireDrag = {
          source: output.closest('[data-node-id]')?.dataset.nodeId,
          pointerId: event.pointerId,
          startX: event.clientX,
          startY: event.clientY,
          current: null,
          moved: false,
        };
        output.setPointerCapture(event.pointerId);
        event.preventDefault();
      });
    }

    for (const node of nodes) {
      node.addEventListener('pointerdown', (event) => {
        if (event.button !== 0 || event.target.closest('.demo-port')) return;
        const boardBox = board.getBoundingClientRect();
        const nodeBox = node.getBoundingClientRect();
        drag = {
          pointerId: event.pointerId,
          node,
          startX: event.clientX,
          startY: event.clientY,
          left: nodeBox.left - boardBox.left,
          top: nodeBox.top - boardBox.top,
        };
        node.setPointerCapture(event.pointerId);
        event.preventDefault();
      });
    }

    document.addEventListener('pointermove', (event) => {
      if (wireDrag && event.pointerId === wireDrag.pointerId) {
        wireDrag.moved = wireDrag.moved
          || Math.hypot(event.clientX - wireDrag.startX, event.clientY - wireDrag.startY) > 6;
        if (wireDrag.moved) {
          wireDrag.current = { x: event.clientX, y: event.clientY };
          renderWires();
        }
        return;
      }
      if (!drag || event.pointerId !== drag.pointerId) return;
      const left = Math.max(0, Math.min(board.clientWidth - drag.node.offsetWidth, drag.left + event.clientX - drag.startX));
      const top = Math.max(12, Math.min(board.clientHeight - drag.node.offsetHeight - 12, drag.top + event.clientY - drag.startY));
      drag.node.style.left = `${(left / board.clientWidth) * 100}%`;
      drag.node.style.top = `${top}px`;
      renderWires();
    });

    const endDrag = (event) => {
      if (wireDrag && event.pointerId === wireDrag.pointerId) {
        const currentWire = wireDrag;
        wireDrag = null;
        if (currentWire.moved) {
          const target = document.elementFromPoint(event.clientX, event.clientY)?.closest('.demo-port-in');
          const targetId = target?.closest('[data-node-id]')?.dataset.nodeId;
          if (targetId) connect(currentWire.source, targetId);
          else announce('To connect nodes, drop the wire on an input port.');
          suppressPortClick = true;
          window.setTimeout(() => { suppressPortClick = false; }, 0);
          render();
        } else {
          renderWires();
        }
      }
      if (drag && event.pointerId === drag.pointerId) drag = null;
    };
    document.addEventListener('pointerup', endDrag);
    document.addEventListener('pointercancel', endDrag);
    window.addEventListener('resize', renderWires);
    canvas.querySelector('.demo-canvas-viewport')?.addEventListener('scroll', renderWires, { passive: true });

    resetButton?.addEventListener('click', () => {
      connections = initialConnections.map((connection) => ({ ...connection }));
      connectionNumber = initialConnections.length;
      selectedOutput = null;
      wireDrag = null;
      for (const [id, position] of initialPositions) {
        const node = nodeFor(id);
        if (node) {
          node.style.left = position.left;
          node.style.top = position.top;
        }
      }
      announce('Demo reset. Original connections and node positions restored.');
      render();
    });

    requestAnimationFrame(render);
  }
})();
