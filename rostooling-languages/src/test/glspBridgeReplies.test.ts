import * as assert from 'node:assert';

import { GlspClientBridge } from '../glsp/GlspClientBridge';

suite('GLSP bridge request replies', () => {
  test('a reload ignores the model and markers an earlier operation still has in flight', async () => {
    const bridge = new GlspClientBridge({ autoSpawn: false });
    const internals = bridge as unknown as {
      connectedSession: () => Promise<unknown>;
      handleServerActionMessage: (msg: { clientId: string; action: Record<string, unknown> }) => void;
    };
    const clientId = 'replies';
    const sent: { kind: string; requestId: string }[] = [];
    const connection = {
      sendNotification: async (_method: string, params: { action: { kind: string; requestId: string } }) => {
        sent.push(params.action);
      },
    };
    internals.connectedSession = async () => connection;

    const receive = (action: Record<string, unknown>) =>
      internals.handleServerActionMessage({ clientId, action });
    const sentRequest = async (kind: string) => {
      await new Promise((r) => setImmediate(r));
      const action = sent.find((a) => a.kind === kind);
      assert.ok(action, `${kind} was not sent`);
      return action.requestId;
    };

    const model = bridge.reloadModel(clientId, '/tmp/replies.ros2', 'replies:\n');
    const modelId = await sentRequest('requestModel');
    receive({ kind: 'updateModel', newRoot: { id: 'stale', type: 'graph' } });
    receive({ kind: 'setModel', responseId: modelId, newRoot: { id: 'reloaded', type: 'graph' } });
    assert.strictEqual((await model).id, 'reloaded');

    const markers = bridge.requestMarkers(clientId);
    const markersId = await sentRequest('requestMarkers');
    receive({ kind: 'setMarkers', markers: [{ label: 'stale', kind: 'error' }] });
    receive({ kind: 'setMarkers', responseId: markersId, markers: [] });
    assert.deepStrictEqual(await markers, []);
  });
});
