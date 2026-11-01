# LocalAI RunPod Deployment

This repository contains configuration files to deploy LocalAI on RunPod infrastructure using Docker Compose.

## Getting Started

### Prerequisites
- Docker
- Docker Compose
- RunPod account (optional, for deployment)

### Running the Project

To start the services locally:

```bash
docker-compose up -d
```

### Ports

The following ports are exposed:

- `8080` - LocalAI API endpoint
- `8081` - LocalAI Web UI (if enabled)

### Stopping the Project

To stop the services:

```bash
docker-compose down
```

## Deployment on RunPod

This setup is optimized for deployment on RunPod. You can use the provided docker-compose.yml file to deploy the LocalAI service to RunPod.

## API Endpoints Examples

Once the service is running, you can interact with it using curl commands:

### LocalAI API Endpoints

```bash
# Get model list
curl -X GET http://localhost:8080/v1/models

# Create a completion
curl -X POST http://localhost:8080/v1/completions \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "Hello, how are you?",
    "max_tokens": 50
  }'

# Create a chat completion
curl -X POST http://localhost:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [
      {"role": "user", "content": "Hello, how are you?"}
    ],
    "max_tokens": 50
  }'
```

### RunPod API Endpoints (if applicable)

```bash
# Get information about a pod
curl -X GET http://localhost:8000/runpod/pods/my-first-pod

# List all pods
curl -X GET http://localhost:8000/runpod/pods

# Create a new pod
curl -X POST http://localhost:8000/runpod/pods \
  -H "Content-Type: application/json" \
  -d '{
    "name": "my-new-pod",
    "image": "localai/localai:latest"
  }'
```

## Configuration

The project uses standard LocalAI configuration. Customize the setup by modifying:
- `docker-compose.yml` - Service configuration
- Environment variables in `.env` file (if present)

For more information about LocalAI, visit: https://localai.io/