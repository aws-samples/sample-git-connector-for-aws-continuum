#!/usr/bin/env python3
"""Create the Continuum S3 integration and environment for a deployed connector stack.

CloudFormation has no Continuum resource types, so this step uses the API.
Safe to re-run: an integration for the same bucket and an environment with the same name
are reused instead of created again. scripts/install.sh does the same and is the usual path.

Usage:
  python3 scripts/setup_continuum.py --stack-name continuum-connector --region us-east-1 \
      [--name my-env] [--scan-frequency PT0H] [--allowed-domain registry.npmmirror.com ...]
"""
import argparse
import hashlib
import json
import sys

import boto3


def stack_info(cfn, stack_name):
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    params = {p["ParameterKey"]: p.get("ParameterValue", "") for p in stack.get("Parameters", [])}
    return outputs, params


def token(*parts):
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stack-name", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--name", help="Integration/environment name (default: ProjectName)")
    ap.add_argument("--scan-frequency", default="PT0H",
                    choices=["PT0H", "P1D", "P2D", "P7D"],
                    help="PT0H = no Continuum schedule (repo-sync starts the scans). Default PT0H.")
    ap.add_argument("--allowed-domain", action="append", default=[],
                    help="Extra dependency domains the build may reach (repeatable).")
    ap.add_argument("--no-patches", action="store_true", help="Do not create patches.")
    args = ap.parse_args()

    session = boto3.Session(region_name=args.region)
    outputs, params = stack_info(session.client("cloudformation"), args.stack_name)
    name = args.name or params["ProjectName"]
    bucket = outputs["BucketName"]
    role_arn = outputs["IntegrationRoleArn"]
    external_id = params["ExternalId"]

    ct = session.client("continuum")

    existing = [i for page in ct.get_paginator("list_integrations").paginate() for i in page.get("items", [])
                if i.get("name") == name and i.get("providerDetails", {}).get("s3", {}).get("bucket") == bucket]
    if existing:
        integration_id = existing[0]["integrationId"]
        print(f">> Reusing S3 integration {integration_id}")
    else:
        print(f">> Creating S3 integration '{name}' for bucket {bucket}")
        integ = ct.create_integration(
            clientToken=token("integration", name, bucket, role_arn, external_id),
            name=name,
            providerConfiguration={"s3": {"bucket": bucket, "roleArn": role_arn, "externalId": external_id}},
        )
        integration_id = integ["integrationId"]
        print(f"   integrationId = {integration_id}")

    envs = [e for page in ct.get_paginator("list_environments").paginate() for e in page.get("items", [])
            if e.get("name") == name]
    if envs:
        print(json.dumps({"integrationId": integration_id, "environmentId": envs[0]["environmentId"]}, indent=2))
        print("\nEnvironment already exists; reusing it. Put environmentId into params.env (EnvironmentId=).")
        return 0

    env_cfg = {
        "scanFrequency": args.scan_frequency,
        # API default is DISABLED; the console checkbox defaults to on.
        "patchCreationPolicy": "DISABLED" if args.no_patches else "ENABLED",
    }
    if args.allowed_domain:
        env_cfg["network"] = {"allowedDomains": args.allowed_domain}

    print(f">> Creating environment '{name}'")
    env = ct.create_environment(
        name=name,
        configuration={"codeConfiguration": {
            "sourceConfiguration": {"s3Sources": [{
                "integrationId": integration_id,
                "codePrefix": "code/",
                "contextPrefix": "context/",
            }]},
            "environmentConfiguration": env_cfg,
        }},
    )
    print(json.dumps({"integrationId": integration_id,
                      "environmentId": env["environmentId"],
                      "environmentArn": env["environmentArn"]}, indent=2))
    print("\nNote: creating an environment starts the first scan. "
          "Put environmentId into params.env (EnvironmentId=) and re-run scripts/deploy.sh.")


if __name__ == "__main__":
    sys.exit(main())
