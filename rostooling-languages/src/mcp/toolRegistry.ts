import type { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { z } from 'zod';

// ============================================================================
// Behaviour shared by every MCP tool: a failure always says what failed, and the model
// editing tools can be run as one batch with a short reply.
// ============================================================================

interface ToolReply {
  isError?: boolean;
  content: { type: 'text'; text: string }[];
}

type ToolHandler = (args: Record<string, unknown>, extra?: unknown) => Promise<ToolReply>;

interface RegisteredHandler {
  shape: z.ZodRawShape;
  handler: ToolHandler;
}

/** The tools a batch may run: those that edit a .ros, .ros2 or .rossystem model. */
const BATCHABLE = /^ros2?_(add|set|remove|attach|connect)_/;

/** A message for any thrown value; some errors (a refused socket connection) carry an empty one. */
export function describeError(err: unknown): string {
  if (!(err instanceof Error)) return String(err) || 'unknown error';
  if (err.message) return err.message;
  const causes = (err as { errors?: unknown[] }).errors;
  if (Array.isArray(causes) && causes.length) return causes.map(describeError).join('; ');
  const code = (err as { code?: unknown }).code;
  const at = err.stack?.split('\n').find((line) => line.trim().startsWith('at '))?.trim();
  return [err.name, code, at].filter(Boolean).join(' ') || 'unknown error';
}

export async function runBatch(
  tools: Map<string, RegisteredHandler>,
  operations: { tool: string; arguments: Record<string, unknown> }[],
  stopOnError: boolean
): Promise<{ success: boolean; applied: number; results: Record<string, unknown>[]; notRun: number }> {
  const results: Record<string, unknown>[] = [];
  let applied = 0;
  for (const [index, op] of operations.entries()) {
    let outcome: Record<string, unknown>;
    try {
      const entry = BATCHABLE.test(op.tool) ? tools.get(op.tool) : undefined;
      if (!entry) throw new Error(`'${op.tool}' is not a model editing tool a batch can run.`);
      const reply = await entry.handler(z.object(entry.shape).strict().parse(op.arguments));
      const text = reply.content[0]?.text || '{}';
      let body: { success?: boolean; error?: string; errors?: unknown[] };
      try {
        body = JSON.parse(text);
      } catch {
        body = reply.isError ? { error: text } : {};
      }
      const success = !reply.isError && body.success !== false && !body.error;
      outcome = {
        success,
        ...(body.error ? { error: body.error } : {}),
        ...(!success && body.errors?.length ? { errors: body.errors } : {}),
      };
    } catch (err) {
      outcome = { success: false, error: describeError(err) };
    }
    results.push({ index, tool: op.tool, ...outcome });
    if (outcome.success) applied++;
    else if (stopOnError) break;
  }
  return { success: applied === operations.length, applied, results, notRun: operations.length - results.length };
}

/** Wraps every tool registered on `server` after this call, and adds `ros_batch`. */
export function instrumentTools(server: McpServer): void {
  const tools = new Map<string, RegisteredHandler>();
  const register = server.tool.bind(server) as (...args: unknown[]) => unknown;
  (server as unknown as { tool: (...args: unknown[]) => unknown }).tool = (...args: unknown[]) => {
    const name = String(args[0]);
    const callback = args[args.length - 1] as (...a: unknown[]) => Promise<ToolReply>;
    const guarded = async (...a: unknown[]): Promise<ToolReply> => {
      try {
        return await callback(...a);
      } catch (err) {
        throw new Error(`${name} failed: ${describeError(err)}`);
      }
    };
    const shape = args.slice(1, -1).find((x) => typeof x === 'object' && x !== null) as z.ZodRawShape | undefined;
    tools.set(name, { shape: shape || {}, handler: guarded });
    return register(...args.slice(0, -1), guarded);
  };

  server.tool(
    'ros_batch',
    'Runs several model editing tools (ros_add_*, ros2_add_*, ros_set_*, ros2_set_*, *_remove_element, ros_connect_interfaces, ros_attach_plugins) in order and replies with one short result per operation, without the model dumps the single tools return. Use it to build or change a model in one call. Not atomic: every successful operation is saved, and a failure does not undo earlier ones.',
    {
      operations: z
        .array(
          z.object({
            tool: z.string().describe('Tool name, e.g. "ros2_add_interface".'),
            arguments: z.record(z.string(), z.unknown()).describe('The arguments that tool takes.'),
          })
        )
        .min(1),
      stop_on_error: z.boolean().optional().default(true).describe('Stop at the first failed operation (default).'),
    },
    async ({ operations, stop_on_error }) => {
      const outcome = await runBatch(
        tools,
        operations as { tool: string; arguments: Record<string, unknown> }[],
        stop_on_error
      );
      return {
        ...(outcome.success ? {} : { isError: true }),
        content: [{ type: 'text' as const, text: JSON.stringify(outcome, null, 2) }],
      };
    }
  );
}
