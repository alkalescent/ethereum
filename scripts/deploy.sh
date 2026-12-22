#!/bin/bash
#
# Deploy CloudFormation stack for Ethereum staking infrastructure.
# Usage: DEPLOY_ENV=prod ./scripts/deploy.sh
#        DRY_RUN=true ./scripts/deploy.sh
#

set -eu

# Configuration
DEPLOY_ENV=${DEPLOY_ENV:-dev}
DRY_RUN=${DRY_RUN:-false}

# Select params file based on environment
if [[ "${DEPLOY_ENV}" = "dev" ]]; then
    PARAMS_FILE=dev-parameters.env
else
    PARAMS_FILE=parameters.env
fi

# --- Functions ---

get_snapshot_id() {
    # Print the ID of the snapshot that the SSM parameter names, or nothing before the
    # first one. A fresh volume has no slashing protection history, so a failed read or
    # an unfinished snapshot ends the deploy.
    local snapshot_id state

    # Unlike get-parameter, this doesn't fail when the parameter doesn't exist
    snapshot_id=$(aws ssm get-parameters --names "${DEPLOY_ENV}_staking_snapshot" \
        --query 'Parameters[0].Value' --output text) || return 1
    if [[ "${snapshot_id}" = "None" ]]; then
        echo "ℹ️  No snapshot parameter found, starting fresh" >&2
        return
    fi

    state=$(aws ec2 describe-snapshots --snapshot-ids "${snapshot_id}" \
        --query 'Snapshots[0].State' --output text) || return 1
    if [[ "${state}" != "completed" ]]; then
        echo "❌ Snapshot ${snapshot_id} is not completed: ${state}" >&2
        return 1
    fi

    echo "📦 Found valid snapshot: ${snapshot_id}" >&2
    echo "${snapshot_id}"
}

deploy_stack() {
    # Deploy CloudFormation stack.
    # Read params file into array (one param per line)
    local -a params=()
    while IFS= read -r line || [[ -n "${line}" ]]; do
        [[ -n "${line}" ]] && params+=("${line}")
    done < "${PARAMS_FILE}"
    params+=("SnapshotId=${SNAPSHOT_ID}")

    local -a args=(
        --stack-name "ECS-${DEPLOY_ENV}-staking-cluster"
        --template-file template.yaml
        --parameter-overrides "${params[@]}"
        --capabilities CAPABILITY_NAMED_IAM
        --no-fail-on-empty-changeset
    )

    if [[ "${DRY_RUN}" = "true" ]]; then
        echo "🔍 Dry run mode - creating changeset without executing"
        aws cloudformation deploy "${args[@]}" --no-execute-changeset
        echo "✅ Changeset created. Review in AWS Console before executing."
        return
    fi

    aws cloudformation deploy "${args[@]}"
}

update_ecs_service() {
    # Force new deployment of ECS service.
    # https://docs.aws.amazon.com/cli/latest/reference/ecs/update-service.html
    aws ecs update-service \
        --cluster "${DEPLOY_ENV}-staking-cluster" \
        --service "${DEPLOY_ENV}_staking_service" \
        --task-definition "${DEPLOY_ENV}_eth_staker" \
        --force-new-deployment
}

# --- Main ---

SNAPSHOT_ID=$(get_snapshot_id)

# Called outside a condition so that set -e stops on a failed deploy
deploy_stack

if [[ "${DRY_RUN}" != "true" ]]; then
    update_ecs_service
fi
