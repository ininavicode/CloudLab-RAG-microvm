#!/bin/bash
set -e

REGION=${AWS_REGION:-us-east-1}
STACK_NAME="jmejias-rag-microvm-stack"
IMAGE_NAME="jmejias-microvm-rag-image"

# 1. Terminate the existing MicroVM if it's in the .env file
if [ -f .env ]; then
    source .env
    if [ -n "$MICROVM_ID" ]; then
        echo "Terminating existing MicroVM: $MICROVM_ID"
        aws lambda-microvms terminate-microvm \
            --microvm-identifier "$MICROVM_ID" \
            --region "$REGION" || echo "MicroVM $MICROVM_ID may already be terminated."
    fi
else
    echo "No .env file found. Skipping termination of existing MicroVM."
fi

# 2. Get necessary ARNs to start a new one
echo "Fetching Execution Role ARN from CloudFormation..."
EXECUTION_ROLE_ARN=$(aws cloudformation describe-stacks \
    --stack-name "$STACK_NAME" \
    --region "$REGION" \
    --query "Stacks[0].Outputs[?OutputKey=='ExecutionRoleArn'].OutputValue" \
    --output text)

if [ -z "$EXECUTION_ROLE_ARN" ] || [ "$EXECUTION_ROLE_ARN" == "None" ]; then
    echo "Error: Could not retrieve ExecutionRoleArn from stack $STACK_NAME."
    exit 1
fi

echo "Fetching Image ARN..."
IMAGE_ARN=$(aws lambda-microvms list-microvm-images \
    --region "$REGION" \
    --query "items[?name=='$IMAGE_NAME'].imageArn" \
    --output text)

if [ -z "$IMAGE_ARN" ] || [ "$IMAGE_ARN" == "None" ]; then
    echo "Error: Could not retrieve Image ARN for image $IMAGE_NAME."
    exit 1
fi

# 3. Run a new MicroVM
echo "Running new MicroVM from image: $IMAGE_ARN"
RUN_OUTPUT=$(aws lambda-microvms run-microvm \
    --image-identifier "$IMAGE_ARN" \
    --execution-role-arn "$EXECUTION_ROLE_ARN" \
    --ingress-network-connectors "arn:aws:lambda:$REGION:aws:network-connector:aws-network-connector:ALL_INGRESS" \
    --egress-network-connectors "arn:aws:lambda:$REGION:aws:network-connector:aws-network-connector:INTERNET_EGRESS" \
    --idle-policy '{"autoResumeEnabled":true,"maxIdleDurationSeconds":900,"suspendedDurationSeconds":300}' \
    --region "$REGION")

MICROVM_ID=$(echo "$RUN_OUTPUT" | jq -r '.microvmId')
ENDPOINT=$(echo "$RUN_OUTPUT" | jq -r '.endpoint')

if [ -z "$MICROVM_ID" ] || [ "$MICROVM_ID" == "null" ]; then
    echo "Error: Failed to launch new MicroVM. Output:"
    echo "$RUN_OUTPUT"
    exit 1
fi

echo "Waiting for new MicroVM to reach RUNNING state..."
while true; do
    MVM_STATE=$(aws lambda-microvms get-microvm \
        --microvm-identifier "$MICROVM_ID" \
        --region "$REGION" \
        --query "state" \
        --output text)
    echo "  Current MicroVM state: $MVM_STATE"
    if [ "$MVM_STATE" = "RUNNING" ]; then
        echo "MicroVM is running."
        break
    elif [ "$MVM_STATE" = "FAILED" ]; then
        echo "Error: MicroVM FAILED to run."
        exit 1
    fi
    sleep 3
done

if [[ "$ENDPOINT" != http* ]]; then
    ENDPOINT="https://$ENDPOINT"
fi

# 4. Update .env
echo "Writing connection info to .env file..."
cat > .env <<EOF
MICROVM_URL=$ENDPOINT
MICROVM_ID=$MICROVM_ID
EOF
echo "=========================================="
echo "New MicroVM is ready!"
echo "Endpoint: $ENDPOINT"
echo "ID:       $MICROVM_ID"
echo "=========================================="
