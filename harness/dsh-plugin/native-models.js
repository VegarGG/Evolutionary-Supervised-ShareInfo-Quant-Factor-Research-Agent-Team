/** Guard extensions around DSH's pi-ai provider supporting single or heterogeneous model lists. */
import { credentialRef } from '@deepseek-ai/dsh-credentials'

export async function guardNativeModels(ctx, config) {
  const allowedProviders = new Set(['zai-coding-cn', 'qfh-deepseek-chat'])
  const allowedModels = new Set(
    Array.isArray(config.allowedModels) && config.allowedModels.length
      ? config.allowedModels
      : [config.model]
  )
  const keyRef = credentialRef('ZAI_CODING_CN_API_KEY')
  const oldRef = credentialRef('QFH_GLM_CODING_CREDENTIAL')
  const old = await ctx.credentials.resolve(oldRef)
  if (old) {
    let value
    try { value = JSON.parse(old.value) } catch {}
    if (value && typeof value.api_key === 'string' && value.api_key.trim()) {
      if (!(await ctx.credentials.resolve(keyRef))) {
        await ctx.credentials.set(keyRef, value.api_key.trim())
      }
      await ctx.credentials.unset(oldRef)
    }
  }
  ctx.on('internal/config', (fiber, next) => {
    const raw = next()
    if (fiber.entry?.options.id !== 'llm-pi-ai') return raw
    const profiles = raw?.providers
    if (!profiles) throw new Error('Research guard: llm-pi-ai providers missing')
    for (const [pid, profile] of Object.entries(profiles)) {
      if (!allowedProviders.has(pid)) {
        throw new Error(`Research guard: unauthorized provider ${pid}`)
      }
      if (typeof profile?.baseURL === 'string' && profile.baseURL !== config.relayURL) {
        throw new Error(`Research guard: ${pid} must use the guarded loopback relay`)
      }
      if (profile?.models !== undefined) {
        if (
          !Array.isArray(profile.models) ||
          profile.models.length === 0 ||
          profile.models.some(m => !allowedModels.has(m.id) || m.maxTokens > config.maxTokens)
        ) {
          throw new Error('Research guard: model list contains unauthorized model or token cap')
        }
      }
    }
    return raw
  })
  ctx.on('llm-pi-ai/request-headers', (request, headers, next) => {
    if (
      !allowedProviders.has(request.provider) ||
      !allowedModels.has(request.model) ||
      request.baseURL !== config.relayURL ||
      !request.sessionId
    ) {
      throw new Error('Research guard refused an unauthorized provider, model or endpoint.')
    }
    headers.set('x-qfh-relay-key', config.relayCredential)
    headers.set('x-qfh-session-id', request.sessionId)
    return next()
  })
}
