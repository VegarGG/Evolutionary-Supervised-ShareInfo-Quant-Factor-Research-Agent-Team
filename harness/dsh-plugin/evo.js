/** Native DSH Stage A Evolutionary Factor Research Plugin (Heterogeneous Roles + Fast Daemon). */
import Schema from '@deepseek-ai/schemastery'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { guardNativeModels } from './native-models.js'

export const name = 'qfh-evo'
export const inject = ['llm', 'tools', 'subagents', 'agentTeams', 'credentials']

export const Config = Schema.object({
  daemonURL: Schema.string().required(),
  daemonToken: Schema.string().required(),
  relayURL: Schema.string().required(),
  relayCredential: Schema.string().required(),
  allowedModels: Schema.array(Schema.string()).required(),
  workerProviderId: Schema.string().default('zai-coding-cn'),
  workerModel: Schema.string().default('glm-5.3-flash'),
  workerEffort: Schema.string().default('low'),
  workerMaxTokens: Schema.number().default(8192),
  criticProviderId: Schema.string().default('zai-coding-cn'),
  criticModel: Schema.string().default('glm-5.4'),
  criticEffort: Schema.string().default('high'),
  criticMaxTokens: Schema.number().default(12288),
})

async function callDaemon(config, op, sessionId, args, signal) {
  const response = await fetch(config.daemonURL, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-qfh-daemon-token': config.daemonToken,
    },
    body: JSON.stringify({ op, session_id: sessionId, args: args ?? {} }),
    signal: signal ?? undefined,
  })
  if (!response.ok) {
    throw new Error(`Research daemon HTTP ${response.status}`)
  }
  const body = await response.json()
  if (!body.ok) {
    return { ok: false, error: String(body.error ?? 'daemon error') }
  }
  return JSON.parse(JSON.stringify(body.result))
}

export async function apply(ctx, config) {
  const relay = new URL(config.relayURL)
  if (relay.hostname !== '127.0.0.1' || relay.protocol !== 'http:') {
    throw new Error('QFH Evo model transport must route through 127.0.0.1 guard relay')
  }
  await guardNativeModels(ctx, {
    relayURL: config.relayURL,
    relayCredential: config.relayCredential,
    allowedModels: config.allowedModels,
    maxTokens: Math.max(config.workerMaxTokens, config.criticMaxTokens, 16384),
  })

  const output = {
    schema: { type: 'json' },
    render: (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }],
  }
  const register = tool => ctx.effect(() => ctx.tools.register(defineTool({ output, ...tool })))
  const rpc = (op, args, exec, signal = exec.signal) => {
    if (!exec.agent) throw new Error('An owning native DSH session is required')
    return callDaemon(config, op, exec.agent.session.id, args, signal)
  }

  register({
    name: 'archive_status',
    description: 'Read dataset W0 scope, MAP-Elites frontier, unexplored families, top mutation targets, pending critic candidates, dead-end lessons, and qfr-dsl/1 operator reference.',
    parameters: {},
    execute: (_args, exec) => rpc('archive_status', {}, exec),
  })

  register({
    name: 'start_generation',
    description: 'Orchestrator only: advance to the next evolutionary generation with a concise plan note.',
    parameters: {
      plan_note: { type: 'string', required: true, description: 'Brief plan for this generation' },
    },
    isConcurrencySafe: () => false,
    execute: (args, exec) => rpc('start_generation', args, exec),
  })

  register({
    name: 'validate_dsl',
    description: 'Free, unlimited check of a qfr-dsl/1 expression (syntax, AST complexity, no-lookahead prefix test, coverage, and 40-date fingerprint duplicate check). Does NOT consume W0 evaluation quota.',
    parameters: {
      expression: { type: 'string', required: true, description: 'qfr-dsl/1 formula, e.g. Rank(-Pct($close, 5))' },
      expected_sign: { type: 'integer', enum: [1, -1], required: true, description: '1 if higher score predicts higher return, -1 if lower' },
      horizon_days: { type: 'integer', enum: [1, 5, 10, 20], description: 'Forward return horizon in trading days (default 5)' },
    },
    execute: (args, exec) => rpc('validate_dsl', args, exec),
  })

  register({
    name: 'evaluate_w0_bounded',
    description: 'Factor Worker tool: run protocol-locked W0 factor & backtest diagnostics (quota-capped at 6 unique evaluations per worker). Returns coarsened RankIC, sub-period consistency, turnover/Sharpe bands, DiagnosticFlags, and parent mutation deltas.',
    parameters: {
      expression: { type: 'string', required: true, description: 'qfr-dsl/1 formula' },
      expected_sign: { type: 'integer', enum: [1, -1], required: true },
      horizon_days: { type: 'integer', enum: [1, 5, 10, 20], description: 'Default 5' },
      parent_id: { type: 'string', description: 'Optional parent candidate_id (e.g. cand_0001) when mutating/repairing' },
    },
    isConcurrencySafe: () => false,
    execute: (args, exec) => rpc('evaluate_w0_bounded', args, exec),
  })

  register({
    name: 'submit_candidate',
    description: 'Factor Worker tool: submit a W0-evaluated, non-duplicate qfr-dsl/1 candidate into the ShareInfo Archive.',
    parameters: {
      expression: { type: 'string', required: true },
      expected_sign: { type: 'integer', enum: [1, -1], required: true },
      horizon_days: { type: 'integer', enum: [1, 5, 10, 20], required: true },
      economic_family: {
        type: 'string',
        enum: [
          'momentum_trend',
          'mean_reversion',
          'volatility_risk',
          'liquidity_volume_flow',
          'price_range_microstructure',
          'relative_value_cross',
        ],
        required: true,
      },
      variation_op: {
        type: 'string',
        enum: ['explore', 'llm_mutation', 'crossover', 'repair', 'simplify'],
        required: true,
      },
      parent_ids: {
        type: 'array',
        items: { type: 'string' },
        description: 'Empty for explore; 1 parent_id for mutation/repair/simplify; 2 for crossover',
      },
      hypothesis: { type: 'string', required: true, description: 'Economic intuition (10..2000 chars)' },
      mechanism: { type: 'string', required: true, description: 'Market behavior / microstructure mechanism (10..2000 chars)' },
      falsification: { type: 'string', required: true, description: 'Regimes or conditions where this factor would fail' },
      change_summary: { type: 'string', description: 'Required when parent_ids is non-empty: what changed vs parent and why' },
    },
    isConcurrencySafe: () => false,
    execute: (args, exec) => rpc('submit_candidate', args, exec),
  })

  register({
    name: 'record_dead_end',
    description: 'Factor Worker tool: record a concise failed-mutation lesson so peers and later generations avoid repeating dead ends.',
    parameters: {
      attempted_expression: { type: 'string', required: true },
      failure_mode: { type: 'string', required: true, description: 'e.g. HIGH_TURNOVER, WEAK_SIGNAL, CROWDED_WITH_LIBRARY' },
      lesson: { type: 'string', required: true, description: 'Concise takeaway (10..600 chars)' },
      parent_id: { type: 'string', description: 'Optional parent candidate_id' },
    },
    isConcurrencySafe: () => false,
    execute: (args, exec) => rpc('record_dead_end', args, exec),
  })

  register({
    name: 'inspect_candidate',
    description: 'Read full lineage, formula explanation, complexity, rationale, and W0 diagnostics of an archived candidate.',
    parameters: {
      candidate_id: { type: 'string', required: true, description: 'e.g. cand_0001' },
    },
    execute: (args, exec) => rpc('inspect_candidate', args, exec),
  })

  register({
    name: 'submit_critic_review',
    description: 'Critic tool: approve or reject a pending candidate based on economic plausibility, parsimony vs complexity, and sub-period stability.',
    parameters: {
      candidate_id: { type: 'string', required: true, description: 'e.g. cand_0001' },
      verdict: { type: 'string', enum: ['approve', 'reject'], required: true },
      economic_plausibility: { type: 'string', enum: ['strong', 'acceptable', 'weak'], required: true },
      parsimony_assessment: { type: 'string', enum: ['parsimonious', 'acceptable', 'bloated_overfit'], required: true },
      critique_summary: { type: 'string', required: true },
    },
    isConcurrencySafe: () => false,
    execute: (args, exec) => rpc('submit_critic_review', args, exec),
  })

  register({
    name: 'publish_generation_survivors',
    description: 'Orchestrator only: publish Critic-approved candidate_ids to the Independent Evaluator Outbox and optionally complete the current generation.',
    parameters: {
      candidate_ids: { type: 'array', items: { type: 'string' }, required: true },
      complete_generation: { type: 'boolean', description: 'Default true' },
    },
    isConcurrencySafe: () => false,
    execute: (args, exec) => rpc('publish_generation_survivors', args, exec),
  })

  register({
    name: 'spawn_evo_worker',
    description: 'Orchestrator only: spawn a heterogeneous native DSH subagent (factor_worker on fast Flash model, or critic on strong reasoning model) tracked on the Agent Teams board.',
    parameters: {
      role: { type: 'string', enum: ['factor_worker', 'critic'], required: true },
      task_title: { type: 'string', required: true },
      instructions: { type: 'string', required: true },
    },
    isConcurrencySafe: () => true,
    presentCall: args => ({
      card: 'generic',
      title: `Evo ${args.role} · ${args.task_title}`,
      kind: 'other',
      rawInput: args,
    }),
    async execute(args, exec) {
      if (!exec.agent || ctx.subagents.rootOf(exec.agent) !== exec.agent) {
        throw new Error('Only the root Orchestrator can spawn evolution subagents')
      }
      const admitted = await rpc('begin_subagent', { role: args.role }, exec)
      if (admitted.ok === false) return admitted

      const isCritic = args.role === 'critic'
      const provider = isCritic ? config.criticProviderId : config.workerProviderId
      const model = isCritic ? config.criticModel : config.workerModel
      const reasoningEffort = isCritic ? config.criticEffort : config.workerEffort
      const maxTokens = isCritic ? config.criticMaxTokens : config.workerMaxTokens
      const roleDirective = isCritic
        ? 'ROLE: CRITIC. Filter pending candidates in shareinfo_frontier.pending_critic_candidates for parsimony and economic plausibility BEFORE Independent W1/W2 evaluation. Reject bloated (>16 nodes without clear gain), implausible, SIGN_MISMATCH, high-turnover (>0.65), or near-zero RankIC (<0.010) candidates. APPROVE parsimonious, economically coherent candidates with signed_rankic_mean >= 0.012, turnover <= 0.55, and w0_fitness >= 0.05 (even when 20-30 instrument subset NW t-stats are modest) so the Independent W1/W2 Evaluator can test out-of-sample survival. Call submit_critic_review for each pending candidate with concrete mutation suggestions, then reply briefly.'
        : 'ROLE: FACTOR_WORKER. Propose or mutate qfr-dsl/1 formulas ($open, $high, $low, $close, $vwap, $volume, $amount, $ret, $adv20). First check syntax/lookahead/dedup with validate_dsl (free), then evaluate promising expressions with evaluate_w0_bounded (max 6). Smooth high-turnover signals with EMA/Mean/WMA/TsZ and test horizons 5, 10, or 20 to maximize signed_rankic_mean per unit turnover. Submit 1-2 best non-duplicate candidates via submit_candidate (and optional dead-end takeaways via record_dead_end), then reply briefly.'

      let task = null
      if (ctx.agentTeams?.isEnabled(exec.agent)) {
        try {
          task = await ctx.agentTeams.createTask(
            exec.agent,
            { subject: `${admitted.actor}: ${args.task_title}`, description: args.instructions },
            exec.signal
          )
        } catch {
          task = null
        }
      }

      const promptPayload =
        roleDirective +
        '\n\n' +
        JSON.stringify(
          {
            actor: admitted.actor,
            role: admitted.role,
            generation: admitted.generation,
            task_title: args.task_title,
            instructions: args.instructions,
            shareinfo_frontier: admitted.frontier_snapshot,
          },
          null,
          2
        )

      let activation
      try {
        activation = await ctx.subagents.startActivation({
          provider: 'spawn',
          parent: exec.agent,
          childId: admitted.child_id,
          name: admitted.actor,
          label: `${admitted.actor} (${model})`,
          maxDepth: 1,
          delivery: 'caller',
          signal: exec.signal,
          prompt: [{ type: 'text', text: promptPayload }],
          agentOptions: {
            provider,
            model,
            maxTokens,
            ...(reasoningEffort ? { reasoningEffort } : {}),
          },
        })
        if (task) {
          task = await ctx.agentTeams.updateTask(
            exec.agent,
            { taskId: task.id, expectedRevision: task.revision, action: 'reassign', owner: activation.childId },
            exec.signal
          )
        }
        const result = await activation.result
        if (task && result.stopReason !== 'error') {
          task = await ctx.agentTeams.updateTask(
            exec.agent,
            { taskId: task.id, expectedRevision: task.revision, action: 'complete' },
            exec.signal
          )
        }
        return {
          actor: admitted.actor,
          role: args.role,
          model,
          stopReason: result.stopReason,
          summary: result.output,
        }
      } finally {
        await activation?.dispose()
      }
    },
  })
}
