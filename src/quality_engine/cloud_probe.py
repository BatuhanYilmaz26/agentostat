"""Single-use, operator-approved synthetic cloud qualification. No provider SDK required."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quality_engine.schemas.replay import reject_duplicate_keys

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,126}$")]
PROMPT = "Reply with only the uppercase word OK."


class Permit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provider: Literal["aws", "azure", "gcp"]
    region: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")]
    account: Name
    profile: Name
    model: Name
    expected_model: Name
    guardrail: Name | None = None
    version: int | None = Field(default=None, ge=1)
    expires: int
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]
    max_micros: int = Field(gt=0)
    reserve_micros: int = Field(gt=0)

    @model_validator(mode="after")
    def check(self) -> Self:
        if (
            self.region == "global"
            or "latest" in self.model.lower()
            or "latest" in self.expected_model.lower()
            or self.reserve_micros > self.max_micros
        ):
            raise ValueError("Invalid budget or target")
        if self.provider == "aws":
            if (
                not self.guardrail
                or not self.version
                or self.expected_model != self.model
                or not re.fullmatch(r"[a-z0-9]+", self.guardrail)
                or not re.fullmatch(r"[0-9]{12}", self.account)
                or not re.fullmatch(
                    r"(amazon|anthropic|cohere|meta|mistral)\.[a-zA-Z0-9.:-]+", self.model
                )
                or not re.fullmatch(r"[a-z]{2}-[a-z]+-\d", self.region)
            ):
                raise ValueError("Regional AWS model and guardrail required")
        elif self.guardrail or self.version:
            raise ValueError("Unexpected guardrail")
        elif self.provider == "azure":
            if not re.fullmatch("[a-z0-9][a-z0-9-]{1,62}", self.account) or not re.fullmatch(
                "[a-fA-F0-9-]{36}", self.profile
            ):
                raise ValueError("Bad resource or subscription")
        elif (
            not re.fullmatch("[a-z][a-z0-9-]{4,28}[a-z0-9]", self.account)
            or not re.fullmatch("[a-z][a-z0-9-]{4,28}[a-z0-9]", self.profile)
            or not re.fullmatch("[a-z]+-[a-z]+[0-9]+", self.region)
            or ":" in self.model
        ):
            raise ValueError("Bad GCP target")
        return self

    def current(self) -> None:
        if not 0 < self.expires - time.time() <= 3600:
            raise ValueError("Require fresh approval")


def cli(name: str, *args: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ValueError("CLI unavailable")
    env = dict(os.environ)
    if name == "aws":
        env = {k: v for k, v in env.items() if not k.startswith("AWS_")}
        env.update(
            AWS_MAX_ATTEMPTS="1",
            AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true",
            AWS_EC2_METADATA_DISABLED="true",
            AWS_CLI_AUTO_PROMPT="off",
        )
    return subprocess.run(
        [path, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=35,
        check=True,
    ).stdout.strip()


def invoke(p: Permit) -> dict[str, Any]:
    if p.provider == "aws":
        options = (
            "--profile",
            p.profile,
            "--region",
            p.region,
            "--output",
            "json",
            "--no-cli-pager",
        )
        if json.loads(cli("aws", "sts", "get-caller-identity", *options))["Account"] != p.account:
            raise ValueError("Wrong account")
        args = json.dumps(
            dict(
                modelId=p.model,
                messages=[dict(role="user", content=[dict(text=PROMPT)])],
                inferenceConfig=dict(maxTokens=16),
                guardrailConfig=dict(
                    guardrailIdentifier=p.guardrail, guardrailVersion=str(p.version)
                ),
            )
        )
        p.current()
        data = cli("aws", "bedrock-runtime", "converse", "--cli-input-json", args, *options)
        return dict(json.loads(data, object_pairs_hook=reject_duplicate_keys))
    if p.provider == "gcp":
        identity = f"{p.profile}@{p.account}.iam.gserviceaccount.com"
        token = cli(
            "gcloud",
            "auth",
            "print-access-token",
            "--quiet",
            f"--project={p.account}",
            f"--impersonate-service-account={identity}",
        )
        url = (
            f"https://{p.region}-aiplatform.googleapis.com/v1/projects/{p.account}"
            f"/locations/{p.region}/publishers/google/models/{p.model}:generateContent"
        )
        body: dict[str, Any] = dict(
            contents=[dict(role="user", parts=[dict(text=PROMPT)])],
            generationConfig=dict(maxOutputTokens=16),
        )
    else:
        token = cli(
            "az",
            "account",
            "get-access-token",
            "--subscription",
            p.profile,
            "--resource",
            "https://cognitiveservices.azure.com/",
            "--query",
            "accessToken",
            "-o",
            "tsv",
        )
        url = f"https://{p.account}.openai.azure.com/openai/v1/chat/completions"
        body = dict(
            model=p.model, messages=[dict(role="user", content=PROMPT)], max_completion_tokens=16
        )
    if not token or len(token) > 32768 or any(c.isspace() for c in token):
        raise ValueError("Invalid token")
    p.current()
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
        with client.stream(
            "POST", url, headers={"Authorization": "Bearer " + token}, json=body
        ) as r:
            if r.status_code != 200:
                raise ValueError("Provider rejected request")
            raw = bytearray()
            for chunk in r.iter_bytes():
                if len(raw) + len(chunk) > 65536:
                    raise ValueError("Reply too large")
                raw.extend(chunk)
    return dict(json.loads(raw, object_pairs_hook=reject_duplicate_keys))


def receipt(p: Permit, r: dict[str, Any]) -> dict[str, Any]:
    if p.provider == "aws":
        (content,) = r["output"]["message"]["content"]
        ok = r["stopReason"] == "end_turn" and content["text"].strip() == "OK"
        count = r["usage"]["inputTokens"], r["usage"]["outputTokens"]
        identity = "request_only"
    elif p.provider == "gcp":
        (item,) = r["candidates"]
        (part,) = item["content"]["parts"]
        ok = (
            r["modelVersion"] == p.expected_model
            and item["finishReason"] == "STOP"
            and part["text"].strip() == "OK"
        )
        count = r["usageMetadata"]["promptTokenCount"], r["usageMetadata"]["candidatesTokenCount"]
        identity = "response_match"
    else:
        (item,) = r["choices"]
        ok = (
            r["model"] == p.expected_model
            and item["finish_reason"] == "stop"
            and item["message"]["content"].strip() == "OK"
        )
        count = r["usage"]["prompt_tokens"], r["usage"]["completion_tokens"]
        identity = "response_match"
    if not ok or any(type(n) is not int or n < 1 for n in count) or count[1] > 16:
        raise ValueError("Unqualified response")
    return dict(
        provider=p.provider,
        identity=identity,
        prompt_tokens=count[0],
        output_tokens=count[1],
        billed_cost=None,
        currency=p.currency,
        reserved_micros=p.reserve_micros,
    )


def probe(path: Path, approve: str | None) -> dict[str, Any]:
    raw = path.read_bytes()
    p = Permit.model_validate(json.loads(raw, object_pairs_hook=reject_duplicate_keys))
    p.current()
    digest = hashlib.sha256(raw).hexdigest()
    if approve is None:
        return dict(
            preflight=digest,
            provider=p.provider,
            region=p.region,
            max_micros=p.max_micros,
            reserve_micros=p.reserve_micros,
            currency=p.currency,
        )
    if digest != approve:
        raise ValueError("Permit changed")
    # Keep the reservation through timeout, rejection, process failure and success.
    with path.with_suffix(path.suffix + ".reserved").open("x", encoding="ascii") as f:
        f.write(digest)
        f.flush()
        os.fsync(f.fileno())
    return receipt(p, invoke(p))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("permit", type=Path)
    parser.add_argument("--approve")
    args = parser.parse_args()
    try:
        print(json.dumps(probe(args.permit, args.approve)))
    except Exception:
        raise SystemExit(
            "Probe blocked or failed. Check reservation and billing before retry."
        ) from None
