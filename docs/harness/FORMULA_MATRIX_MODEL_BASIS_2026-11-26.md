# Model and price basis for the formula comparison

Verified 26 November 2026 New York. Both arms for each model use Zhipu's China
GLM Coding Plan Pro through the native DSH `zai-coding-cn` Chat Completions
adapter. Both models support maximum reasoning. Their provider IDs are
`glm-5.3-flash` and `glm-5.4`. DSH's model profile explicitly maps selectable
`max` to the wire spelling `max`. The relay checks the requested model and
effort before reserving budget or forwarding, and verifies the model identity
on the returned stream before settling. A success documents the transmitted
effort and returned model. The stream does not independently report an effort
level or the model's internal compute.

- [GLM 5.3 Flash model card and recommended maximum effort](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash)
- [GLM 5.4 Coding Plan availability and effort mapping](https://docs.bigmodel.cn/cn/coding-plan/latest-model)
- [Native DSH manual model effort mappings in the pinned adapter](https://github.com/deepseek-ai/deepseek-harness/blob/e8f7b93a344964de3dca1ace9e72b6e4d6de87cb/packages/llm/llm-pi-ai/src/index.ts#L34-L51)

## Token-equivalent estimates

Each row gives CNY per **million tokens**. The reported token equivalent is
the sum of uncached input, cache-hit input and output multiplied by their
respective rates. Completion counts already include reasoning.

| Model | Uncached input | Cache-hit input | Output | Basis |
| --- | ---: | ---: | ---: | --- |
| GLM 5.3 Flash | 0.80 | 0.23 | 2.80 | Published China model API rates |
| GLM 5.4 | 8.00 | 2.00 | 28.00 | Proxy using 1× the published GLM 5.3 rates |

The provider's 5.4 model card describes the subscription launch and a future
general API launch. The model API pricing table lists 5.3 and Flash and has no
5.4 tariff. At this checkpoint 5.4 uses fewer Coding Plan credits than 5.3 for
each token category. Using the full 5.3 price schedule provides a conservative
relative proxy for the comparison. Its uncertainty persists until there is
a published 5.4 CNY schedule. The estimates value the observed traffic.
They do not measure incremental subscription billing. The original CNY 200
campaign admission limit continues to use the shared ledger's larger reservations
and conservative debits, including outstanding historical reservations.
[Model API pricing](https://docs.bigmodel.cn/cn/guide/start/pricing) · [GLM 5.4 model card](https://docs.bigmodel.cn/cn/guide/models/glm-5.4)

## Subscription quota

Credit coefficients below are per **10,000 tokens** in each category. These
units are also separate from CNY. Peak runs weekdays 14:00–18:00 Beijing. The
plan applies a 50% multiplier outside those hours.

| Model | Uncached input | Cache-hit input | Output |
| --- | ---: | ---: | ---: |
| GLM 5.4 | 4.6 | 1.1 | 16 |
| GLM 5.3, for comparison | 6.9 | 1.7 | 24 |
| GLM 5.3 Flash, 24 November–24 December offer | 1.15 | 0.28 | 4 |
| GLM 5.3 Flash, regular | 2.3 | 0.56 | 8 |

The provider lists 12,000 credits per five hours and 60,000 per week for Pro.
An account balance needs a separate provider reading. Campaign allowance
checks pool historical attempts and use independent upper bounds.
[GLM Coding Plan quota and credits](https://docs.bigmodel.cn/cn/coding-plan/overview)
