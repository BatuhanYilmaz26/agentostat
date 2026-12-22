# Set up a restricted cloud test for Agentostat

Choose **one** provider first. These steps assume an existing billing account and an approved CLI on a trusted workstation. Have an admin create the isolated resources. Keep production data, production identities and production networks out. Only the final probe invokes a model. Account provisioning, logging, deployments and retention may incur their own charges.

## Before granting access

1. Set a maximum **total** cost and currency for the test window. Include model input, reasoning and output, guardrail checks, minimum charges, networking, logging, taxes and any standing charges. Use an on-demand text model with a fixed revision that supports a 16-token reply. Avoid provisioned throughput. Verify current prices and regional availability in the chosen account. Stop if the upper bound is unknown.
2. Create budget alerts to an owner below the limit and at the limit. Set the lowest usable provider quotas. [AWS](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html), [Google](https://cloud.google.com/billing/docs/how-to/budgets) and [Microsoft](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets) budget notifications can lag. For a strict cap require separate enforceable spend controls or stay offline.
3. Choose a single approved region. Exclude global, cross-region and data-zone deployments. Disable model body logging, transcripts and debug output. Keep restricted audit metadata for reconciliation. Use an expiring grant with no resource administration rights. Never share keys, access tokens, session cookies or CLI credential files.

## AWS · Amazon Bedrock

- In a dedicated member account, enable one on-demand regional foundation model supporting [Converse](https://docs.aws.amazon.com/cli/latest/reference/bedrock-runtime/converse.html). Resolve any marketplace or provider terms with an admin first. In Bedrock Guardrails create the test policy, publish a numbered version and record its ID. Do not select DRAFT.
- In IAM Identity Center assign a temporary permission set allowing only `bedrock:InvokeModel` on `arn:aws:bedrock:REGION::foundation-model/MODEL_ID` and [`bedrock:ApplyGuardrail`](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails-permissions.html) on `arn:aws:bedrock:REGION:ACCOUNT:guardrail/GUARDRAIL_ID`. Restrict requested region and enforce the approved guardrail with the Bedrock guardrail identifier condition on invocation. Check effective policy for inherited permissions. No model listing, streaming or administrative permissions are needed for this probe.
- Use [AWS CLI v2 SSO](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sso.html). The SSO portal region may differ from the inference region. Use the standard local config with no endpoint overrides, custom plugins or history recording. Confirm the returned account and role privately.

```powershell
aws configure sso --profile agentostat-test
aws sso login --profile agentostat-test
aws sts get-caller-identity --profile agentostat-test
```

Set `profile` to agentostat-test, `account` to the 12-digit account string and `model` and `expected_model` to the same exact regional model ID. Include `guardrail` and integer `version`. The AWS probe checks STS before inference and passes the guardrail inline. Converse does not attest the serving model in the reply. Reconcile the request against the regional audit record.

## Google Cloud · Vertex AI

- Create a dedicated project, link the limited billing account and enable Vertex AI and the IAM Service Account Credentials API. Choose one supported regional [publisher model](https://docs.cloud.google.com/gemini/platform/models/capabilities/control-generated-output). Create a service account named agentostat-probe without keys.
- Grant it a custom role with [`aiplatform.endpoints.predict`](https://docs.cloud.google.com/gemini/platform/models/access-control) on this project. Grant service use on the quota project only if needed. Restrict allowed models and locations through organization policy where supported. Grant your operator Service Account Token Creator **on this service account only** with an expiry. Review the [impersonation guide](https://docs.cloud.google.com/docs/authentication/use-service-account-impersonation). The probe uses [gcloud short-lived credentials](https://docs.cloud.google.com/sdk/gcloud/reference/auth/print-access-token) internally. Do not print or paste the token.
- Use a separate named CLI configuration. Note your previous active configuration before switching. Replace placeholders locally.

```powershell
gcloud config configurations list
gcloud config configurations create agentostat-test
gcloud auth login
gcloud config set project PROJECT_ID
gcloud config list
```

Set `provider` to gcp, `profile` to agentostat-probe (the service account name before @), `account` to the project ID, `region` to the approved regional location, `model` to the publisher model ID and `expected_model` to its exact returned modelVersion. Omit guardrail and version. Keep agentostat-test active during the run.

## Microsoft Azure · Foundry Azure OpenAI

- Use an isolated subscription or resource group with a dedicated Azure OpenAI resource. Create one **regional Standard** deployment of a pinned model version supporting [v1 chat completions](https://learn.microsoft.com/en-us/azure/ai-foundry/openai/latest). Confirm capacity, content filters, network access, version upgrade policy and region. Disable key-based auth where supported.
- Grant the operator [Cognitive Services OpenAI User](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/configure-entra-id) on this resource only, preferably through time-limited activation. Check inherited grants. Use an isolated Azure CLI directory outside the repository. Confirm [tenant and subscription](https://learn.microsoft.com/en-us/cli/azure/manage-azure-subscriptions-azure-cli) before running.

```powershell
$env:AZURE_CONFIG_DIR = Join-Path $HOME ".azure-agentostat-test"
az login --tenant TENANT_ID
az account set --subscription SUBSCRIPTION_ID
az account show --query "{tenant:tenantId,subscription:id}"
```

Set `provider` to azure, `profile` to the subscription UUID and `account` to the resource name alone. Set `model` to the deployment name and `expected_model` to the exact response model including revision. Omit guardrail and version. The probe requests an Entra token via [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/account) and uses the resource's openai.azure.com endpoint. The region field records your approval. Confirm the deployment location and subscription binding independently in Azure before authorizing a call.

## One-shot verification

From the repository root, save one UTF-8 JSON file without BOM at `secrets/probe.json` in a private local folder. Each file represents one approval. Replace **every** example value. The expired example below cannot run. Amounts are millionths of a currency unit. For example, 100000 USD micros means $0.10. Reserve a conservative upper bound for the whole call. Set expires to a Unix timestamp within the next hour.

```json
{
  "provider": "aws",
  "region": "us-west-2",
  "account": "123456789012",
  "profile": "agentostat-test",
  "model": "amazon.example-v1:0",
  "expected_model": "amazon.example-v1:0",
  "guardrail": "example123",
  "version": 1,
  "expires": 1,
  "budget_id": "trial-001",
  "currency": "USD",
  "max_micros": 100000,
  "reserve_micros": 100000
}
```

Use one budget_id, max_micros and currency for every permit sharing an approved total, including across providers. Choose a new ID only for a separately approved budget. Run from the same checkout and protect secrets/probe-budget.sqlite3 alongside the permits. The first reservation fixes the ceiling and currency. Concurrent reservations serialize in SQLite. An identical permit remains spent after renaming or JSON reformatting. The adjacent marker also blocks reuse at that path. After a denied attempt use a newly approved file and reconcile the markers and ledger before retrying.

Run the offline preflight with the existing environment. It checks syntax, expiry and reservation size. It returns a digest without calling any cloud.

```powershell
[DateTimeOffset]::UtcNow.AddMinutes(20).ToUnixTimeSeconds()
uv run --offline --no-sync python -m quality_engine.cloud_probe secrets/probe.json
```

**Stop here for handoff.** Share only the local file path, provider, region, model or deployment, approved total, currency, expiry and explicit authorization to run once. Keep the profile signed in locally. A digest alone grants no permission.

Only after approval, substitute the reviewed digest in the following command. This step may cost money.

```powershell
uv run --offline --no-sync python -m quality_engine.cloud_probe secrets/probe.json --approve REVIEWED_SHA256
```

The [probe](../src/quality_engine/cloud_probe.py) writes an exclusive adjacent reservation before authentication and sends one fixed synthetic request asking for OK. It accepts a normal stop with usage, checks the response model where available and suppresses raw responses. No automatic application retry or fallback. A reservation persists even on failure. A different working directory, new budget ID, modifications to the ledger or independent cloud use can bypass this local accounting. Remaining micros represent unreserved funds in this checkout. An omitted thoughtsTokenCount supplies no evidence about billed reasoning. It is not a shared billing limit. Reconcile actual charges, hidden tokens, serving location, permissions and retained logs before any new approval. Treat missing usage, unexpected model identity or a timeout as unresolved.

Afterward remove the temporary grants, disable the probe identity and remove test deployments and chargeable resources after preserving required audit evidence. Restore the previous gcloud configuration, end isolated Azure sessions and let AWS SSO credentials expire or revoke the sandbox session. Avoid logging out unrelated profiles. Review final billing after reporting catches up.
