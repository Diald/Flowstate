import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from './App';

vi.mock('@xyflow/react', async () => {
  const React = await import('react');
  return {
    addEdge: (edge: unknown, edges: unknown[]) => [...edges, edge],
    Background: () => null,
    BackgroundVariant: { Dots: 'dots' },
    Controls: () => null,
    MiniMap: () => null,
    ReactFlow: ({ nodes, onNodeClick, onConnect }: any) => React.createElement('div', { 'data-testid': 'workflow-canvas' }, [
      ...nodes.map((node: any) => React.createElement('div', { key: node.id, onClick: () => onNodeClick?.({}, node) }, node.data.label)),
      React.createElement('button', { key: 'connect-test', type: 'button', onClick: () => onConnect?.({ source: 'input', sourceHandle: 'value', target: 'output', targetHandle: 'input' }) }, 'Connect input to output'),
    ]),
    useEdgesState: (initial: any[]) => { const [edges, setEdges] = React.useState(initial); return [edges, setEdges, () => {}] },
    useNodesState: (initial: any[]) => { const [nodes, setNodes] = React.useState(initial); return [nodes, setNodes, () => {}] },
    Handle: () => null,
    Position: { Left: 'left', Right: 'right' },
  };
});

const workflowId = 'workflow-test';
const runId = 'run-test';
const succeededRun = {
  id: runId,
  workflow_id: workflowId,
  status: 'succeeded',
  input: { text: 'the basics of visual AI workflows' },
  output: { value: 'Mock response: Summarize this: the basics of visual AI workflows' },
  error: null,
  started_at: '2026-11-27T12:00:00+00:00',
  completed_at: '2026-11-27T12:00:00.010+00:00',
  nodes: [
    { node_id: 'input', node_name: 'Input', status: 'succeeded', inputs: { supplied: { text: 'the basics of visual AI workflows' } }, outputs: { value: { text: 'the basics of visual AI workflows' } }, logs: ['Executed input node.'], duration_ms: 1 },
    { node_id: 'llm', node_name: 'Summarize', status: 'succeeded', inputs: { prompt: 'Summarize this: the basics of visual AI workflows' }, outputs: { text: 'Mock response: Summarize this: the basics of visual AI workflows' }, logs: ['Executed mock_llm node.'], duration_ms: 1 },
    { node_id: 'output', node_name: 'Output', status: 'succeeded', inputs: { input: 'Mock response: Summarize this: the basics of visual AI workflows' }, outputs: { value: 'Mock response: Summarize this: the basics of visual AI workflows' }, logs: ['Executed output node.'], duration_ms: 1 },
  ],
};

const interruptedRun = {
  id: 'run-interrupted',
  workflow_id: workflowId,
  status: 'interrupted',
  input: { text: 'send one request' },
  output: null,
  error: { message: 'The HTTP request may have completed. Review its side effects before starting another run; this node was not retried.' },
  started_at: '2026-11-27T11:00:00+00:00',
  completed_at: '2026-11-27T11:00:30+00:00',
  nodes: [
    { node_id: 'http', node_name: 'HTTP request', status: 'interrupted', inputs: { url: 'https://api.example.com/charge' }, outputs: {}, error: { message: 'Interrupted while the node was in progress; it was not retried.' }, logs: ['Interrupted while the node was in progress; it was not retried.'], duration_ms: 30000 },
  ],
};

beforeEach(() => {
  const values = new Map<string, string>();
  Object.defineProperty(window, 'localStorage', { configurable: true, value: {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, String(value)),
    removeItem: (key: string) => values.delete(key),
    clear: () => values.clear(),
  }});
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.sessionStorage.clear();
  document.documentElement.removeAttribute('data-theme');
});

describe('workflow acceptance flow', () => {
  it('creates a workflow, runs the mock graph, and inspects the result without a provider call', async () => {
    let definition: any;
    let runCreated = false;
    let validationPasses = true;
    let validationWarnings: string[] = [];
    let runPostCount = 0;
    let createdWorkflow: any = null;
    let originalVersionDefinition: any = null;
    const feedbackItems: any[] = [];
    const calls: Array<{ path: string; method: string }> = [];
    const response = (body: any, status = 200) => ({ ok: status < 400, status, json: async () => body });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
      const parsed = new URL(url);
      const path = parsed.pathname.replace('/api', '');
      const method = init.method || 'GET';
      calls.push({ path, method });
      if (path === '/session') return response({ user_id: 'local', invite_only: false });
      if (path === '/usage') return response({ user_attempts: 0, user_daily_call_limit: 5, user_calls_remaining: 5, user_reported_calls: 0, tokenized_calls: 0, input_tokens: 0, output_tokens: 0, global_attempts: 0, global_daily_call_limit: 10, global_calls_remaining: 10, cost_estimate: null });
      if (path === '/feedback' && method === 'GET') return response(feedbackItems);
      if (path === '/feedback' && method === 'POST') {
        const body = JSON.parse(String(init.body));
        feedbackItems.unshift({ id: 'feedback-1', ...body, created_at: '2026-11-28T00:00:00+00:00' });
        return response({ id: 'feedback-1', category: body.category, created_at: '2026-11-28T00:00:00+00:00' }, 201);
      }
      if (path === '/feedback/feedback-1' && method === 'DELETE') {
        feedbackItems.splice(0, feedbackItems.length);
        return response({ deleted: true });
      }
      if (path === '/workflows' && method === 'GET') return response(createdWorkflow ? [{ ...createdWorkflow, last_run_status: runCreated ? 'succeeded' : null, last_run_at: runCreated ? succeededRun.started_at : null }] : []);
      if (path === '/node-types') return response({ available: [], unavailable: [], providers: ['mock', 'gemini'] });
      if (path === '/workflows' && method === 'POST') {
        definition = JSON.parse(String(init.body)).definition;
        originalVersionDefinition = JSON.parse(JSON.stringify(definition));
        createdWorkflow = { id: workflowId, name: 'Untitled workflow', description: '', definition, updated_at: succeededRun.started_at, current_version_number: 1, current_version_id: 'version-1' };
        return response(createdWorkflow);
      }
      if (path === `/workflows/${workflowId}` && method === 'GET') return response({ id: workflowId, name: 'Untitled workflow', description: '', definition });
      if (path === `/workflows/${workflowId}` && method === 'PATCH') {
        definition = JSON.parse(String(init.body)).definition;
        createdWorkflow = { id: workflowId, name: 'Untitled workflow', description: '', definition, updated_at: succeededRun.started_at };
        return response(createdWorkflow);
      }
      if (path === `/workflows/${workflowId}/versions` && method === 'GET') return response([{ id: 'version-1', version_number: 1, created_at: succeededRun.started_at }]);
      if (path === `/workflows/${workflowId}/versions/version-1` && method === 'GET') return response({ id: 'version-1', version_number: 1, definition: originalVersionDefinition });
      if (path === `/workflows/${workflowId}/runs` && method === 'GET') return response(runCreated ? [succeededRun, interruptedRun] : []);
      if (path === `/workflows/${workflowId}/validate`) return response({ valid: validationPasses, errors: validationPasses ? [] : ['Workflow contains an invalid connection.'], warnings: validationWarnings });
      if (path === `/workflows/${workflowId}/runs` && method === 'POST') {
        runCreated = true;
        runPostCount += 1;
        return response({ ...succeededRun, status: 'queued', output: null, nodes: [] }, 202);
      }
      if (path === `/runs/${runId}/events`) {
        const message = new TextEncoder().encode(`event: run\ndata: ${JSON.stringify(succeededRun)}\n\n`);
        let sent = false;
        return { ok: true, status: 200, body: { getReader: () => ({ read: async () => sent ? { done: true } : (sent = true, { done: false, value: message }) }) } };
      }
      if (path === `/runs/${runId}`) return response(succeededRun);
      if (path === '/runs/run-interrupted') return response(interruptedRun);
      throw new Error(`Unexpected API request: ${method} ${path}`);
    }));

    render(<App />);
    expect(await screen.findByText('0/5 · 0/10')).toBeTruthy();
    expect(screen.getByText('Rates not set')).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: /new workflow/i }));
    expect(await screen.findByTestId('workflow-canvas')).toBeTruthy();
    expect(screen.getByText('Input')).toBeTruthy();
    expect(screen.getByText('Summarize')).toBeTruthy();
    expect(within(screen.getByTestId('workflow-canvas')).getByText('Output')).toBeTruthy();
    expect(screen.getByText('Saved')).toBeTruthy();
    fireEvent.click(within(screen.getByTestId('workflow-canvas')).getByText('Summarize'));
    const prompt = screen.getByDisplayValue('Summarize this: {{nodes.input.value.text}}');
    fireEvent.change(prompt, { target: { value: 'A changed prompt: {{nodes.input.value.text}}' } });
    expect(screen.getByText('Unsaved changes')).toBeTruthy();
    fireEvent.change(prompt, { target: { value: 'Summarize this: {{nodes.input.value.text}}' } });
    expect(screen.getByText('Saved')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Workflow name'), { target: { value: 'Unsaved smoke' } });
    expect(screen.getByText('Unsaved changes')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Workflow name'), { target: { value: 'Untitled workflow' } });
    expect(screen.getByText('Saved')).toBeTruthy();

    fireEvent.click(screen.getAllByRole('button', { name: /run workflow/i })[0]);
    expect(await screen.findByText(/Run succeeded/)).toBeTruthy();
    expect(await screen.findByText('Run completed successfully')).toBeTruthy();
    expect(screen.queryByText('Run failed')).toBeNull();
    expect(calls.some(call => call.path === `/runs/${runId}/events`)).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Summarize succeeded/ }));
    await waitFor(() => expect(screen.getAllByText(/Mock response: Summarize this:/).length).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole('button', { name: 'Run history' }));
    fireEvent.click(await screen.findByRole('button', { name: /Interrupted ·/ }));
    expect(await screen.findByText('Run interrupted')).toBeTruthy();
    expect(screen.getByText(/Review its side effects before starting another run/)).toBeTruthy();
    expect(screen.getByText(/interrupted · 30000ms/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Cancel run' })).toBeNull();
    expect(screen.getByText(/The HTTP request may have completed/)).toBeTruthy();
    const declineDuplicate = vi.spyOn(window, 'confirm').mockReturnValue(false);
    fireEvent.click(screen.getAllByRole('button', { name: /run workflow/i })[0]);
    expect(declineDuplicate).toHaveBeenCalledWith(expect.stringContaining('Inspect the affected service'));
    expect(runPostCount).toBe(1);
    declineDuplicate.mockRestore();
    expect(screen.getByRole('button', { name: 'Run history' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Run history' }));
    fireEvent.click(await screen.findByRole('button', { name: /Succeeded ·/ }));
    expect(await screen.findByText('Run succeeded')).toBeTruthy();
    expect(definition.nodes.map((node: any) => node.data.kind)).toEqual(['input', 'mock_llm', 'output']);
    expect(definition.edges).toHaveLength(2);
    expect(calls.some(call => call.path.includes('validate'))).toBe(true);
    expect(calls.some(call => call.path === `/workflows/${workflowId}/runs` && call.method === 'POST')).toBe(true);
    expect(calls.some(call => call.path.includes('gemini'))).toBe(false);
    validationWarnings = ["Node 'Detached request' is unreachable from an Input node and will be skipped."];
    vi.stubGlobal('confirm', vi.fn(() => true));
    fireEvent.click(screen.getAllByRole('button', { name: /run workflow/i })[0]);
    await waitFor(() => expect(runPostCount).toBe(2));
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining('will be skipped'));
    validationWarnings = [];
    const httpButton = screen.getByRole('button', { name: /HTTP request/i });
    expect((httpButton as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(httpButton);
    expect(within(screen.getByTestId('workflow-canvas')).getByText('HTTP request')).toBeTruthy();
    const agentButton = screen.getByRole('button', { name: /^Agent$/i });
    fireEvent.click(agentButton);
    const agentNode = within(screen.getByTestId('workflow-canvas')).getByText('Agent');
    expect(agentNode).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Configure' }));
    fireEvent.click(agentNode);
    expect(screen.getByDisplayValue('{{nodes.input.value.text}}')).toBeTruthy();
    expect(screen.getByText(/Maximum model turns/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Delete selected node' }));
    expect(within(screen.getByTestId('workflow-canvas')).queryByText('Agent')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Feedback' }));
    expect(await screen.findByRole('dialog', { name: 'Feedback' })).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'The agent tool trace is helpful.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send feedback' }));
    expect(await screen.findByText('The agent tool trace is helpful.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(screen.queryByText('The agent tool trace is helpful.')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Connect input to output' }));
    expect(screen.getByText('Unsaved changes')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /^Save$/ }));
    expect(await screen.findByText('All changes saved')).toBeTruthy();
    expect(definition.edges).toHaveLength(3);
    fireEvent.click(screen.getByRole('button', { name: 'Workflows' }));
    expect(await screen.findByText(/succeeded ·/)).toBeTruthy();
    fireEvent.click(screen.getByText('Untitled workflow'));
    expect(await screen.findByText('Saved')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Versions' }));
    expect(await screen.findByText('Saved versions')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Load draft' }));
    expect(await screen.findByText('Version 1 loaded as a draft. Save to create a new version.')).toBeTruthy();
    expect(calls.some(call => call.path === `/workflows/${workflowId}/versions/version-1`)).toBe(true);
    validationPasses = false;
    fireEvent.click(screen.getAllByRole('button', { name: /run workflow/i })[0]);
    expect(await screen.findByText('Workflow contains an invalid connection.')).toBeTruthy();
    expect(runPostCount).toBe(2);
  });
});


describe('invite sign-in', () => {
  it('keeps the invite token in session storage and sends it to the session endpoint', async () => {
    let authorized = false;
    const token = 'x'.repeat(40);
    const response = (body: any, status = 200) => ({ ok: status < 400, status, json: async () => body });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
      const path = new URL(url).pathname.replace('/api', '');
      if (path === '/session') {
        if ((init.headers as any)?.Authorization !== `Bearer ${token}`) return response({ detail: 'A valid invite token is required.' }, 401);
        authorized = true;
        return response({ user_id: 'tester', invite_only: true });
      }
      if (path === '/usage') return response({ user_attempts: 0, user_daily_call_limit: 5, user_calls_remaining: 5, user_reported_calls: 0, tokenized_calls: 0, input_tokens: 0, output_tokens: 0, global_attempts: 0, global_daily_call_limit: 10, global_calls_remaining: 10, cost_estimate: null });
      if (path === '/workflows') return response([]);
      if (path === '/node-types') return response({ available: [], unavailable: [], providers: ['mock'] });
      throw new Error(`Unexpected API request: ${path}`);
    }));

    render(<App />);
    const input = await screen.findByLabelText('Invite token');
    fireEvent.change(input, { target: { value: token } });
    fireEvent.submit(screen.getByRole('button', { name: 'Continue' }).closest('form')!);
    expect(await screen.findByRole('heading', { name: 'Workflows' })).toBeTruthy();
    expect(authorized).toBe(true);
    expect(window.sessionStorage.getItem('flowstate-access-token')).toBe(token);
  });
});


describe('usage cost estimate', () => {
  it('labels operator-configured cost estimates and shared daily budget clearly', async () => {
    const response = (body: any, status = 200) => ({ ok: status < 400, status, json: async () => body });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const path = new URL(url).pathname.replace('/api', '');
      if (path === '/session') return response({ user_id: 'local', invite_only: false });
      if (path === '/workflows') return response([]);
      if (path === '/usage') return response({
        user_attempts: 2, user_daily_call_limit: 5, global_attempts: 3, global_daily_call_limit: 10,
        cost_estimate: 0.01234, daily_budget_usd: 0.5, tokenized_calls: 2, input_tokens: 1000, output_tokens: 200,
      });
      if (path === '/node-types') return response({ available: [], unavailable: [], providers: ['mock'] });
      throw new Error(`Unexpected API request: ${path}`);
    }));

    render(<App />);
    expect(await screen.findByText('$0.0123 · daily budget $0.50')).toBeTruthy();
  });
});
