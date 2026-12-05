@description('The location used for all deployed resources')
param location string = resourceGroup().location

@description('Tags that will be applied to all resources')
param tags object = {}

@description('Explicit Azure OpenAI endpoint (https://<account>.openai.azure.com)')
param azureOpenAiEndpoint string

@description('Explicit Azure AI Foundry endpoint (https://<account>.services.ai.azure.com)')
param azureFoundryEndpoint string

@description('OpenAI API version')
param openAiApiVersion string = '2025-04-01-preview'

@description('GPT-Live voice model deployment name')
param gptLiveDeploymentName string = 'gpt-live-1'

@description('Responses API domain worker deployment name')
param responsesDeploymentName string = 'gpt-6.2-sol'

@description('Microsoft Decision 1.1 deployment name')
param decisionDeploymentName string = 'decision-1-1'

@description('Embedding model deployment name')
param embeddingDeploymentName string = 'text-embedding-3-small'

@description('Entra ID tenant ID for JWT validation')
param entraTenantId string = ''

@description('Entra ID audience / application ID URI for JWT validation')
param entraAudience string = ''

@description('Trust Azure Container Apps EasyAuth headers forwarded by BFF')
param trustEasyAuthHeaders bool = false

@description('Allowed frontend origins for WebSocket and CORS validation')
param allowedOrigins array = []

@description('Azure Managed Redis endpoint host (required for multi-replica production)')
param redisEndpoint string = ''

@description('Redis TLS port (10000 for Azure Managed Redis, 6380 for Azure Cache for Redis)')
param redisPort int = 10000

@description('Optional JSON array of initial (tenant_id, object_id, customer_id, display_name, role) entitlements')
param bootstrapEntitlements string = ''

@description('The name of the Application Insights')
param applicationInsightsName string

@description('The name of the container apps environment')
param containerAppsEnvironmentName string

@description('Container Registry name')
param containerRegistryName string

@description('The name of the identity')
param identityName string

@description('The name of the image')
param imageName string = ''

@description('Container Port')
param containerPort int = 8765

@description('Specifies if the resource exists')
param exists bool

@description('Endpoint to send OTLP data to for observability')
param otlpEndpoint string

type managedIdentity = {
  resourceId: string
  clientId: string
  principalId: string
}

@description('Unique identifier for user-assigned managed identity.')
param userAssignedManagedIdentity managedIdentity

@description('Name of the app')
param serviceName string = 'backend'

// Deploy Backend Voice Agent Container App with internal-only ingress (external: false)
// and Managed Identity authentication (zero API keys / zero listKeys()).
module backend '../core/host/container-app-upsert.bicep' = {
  name: 'backendContainerApp'
  params: {
    name: serviceName
    location: location
    tags: union(tags, { 'azd-service-name': serviceName })
    identityName: identityName
    imageName: imageName
    exists: exists
    external: false
    stickySessionAffinity: true
    allowedOrigins: allowedOrigins
    containerAppsEnvironmentName: containerAppsEnvironmentName
    containerRegistryName: containerRegistryName
    probes: [
      {
        type: 'Liveness'
        httpGet: {
          path: '/health'
          port: containerPort
        }
        initialDelaySeconds: 10
        periodSeconds: 30
      }
      {
        type: 'Readiness'
        httpGet: {
          path: '/readyz'
          port: containerPort
        }
        initialDelaySeconds: 5
        periodSeconds: 15
      }
    ]
    env: [
      {
        name: 'ENVIRONMENT'
        value: 'production'
      }
      {
        name: 'AUTH_MODE'
        value: 'entra'
      }
      {
        name: 'TRUST_EASY_AUTH_HEADERS'
        value: trustEasyAuthHeaders ? 'true' : 'false'
      }
      {
        name: 'ENTRA_TENANT_ID'
        value: entraTenantId
      }
      {
        name: 'ENTRA_AUDIENCE'
        value: entraAudience
      }
      {
        name: 'ALLOWED_ORIGINS'
        value: join(allowedOrigins, ',')
      }
      {
        name: 'REQUIRE_SHARED_STATE'
        value: 'true'
      }
      {
        name: 'AZURE_REDIS_ENDPOINT'
        value: redisEndpoint
      }
      {
        name: 'REDIS_PORT'
        value: string(redisPort)
      }
      {
        name: 'REDIS_SSL'
        value: 'true'
      }
      {
        name: 'REDIS_USE_ENTRA'
        value: 'true'
      }
      {
        name: 'REDIS_USERNAME'
        value: userAssignedManagedIdentity.principalId
      }
      {
        name: 'BOOTSTRAP_ENTITLEMENTS'
        value: bootstrapEntitlements
      }
      {
        name: 'AZURE_MANAGED_IDENTITY_CLIENT_ID'
        value: userAssignedManagedIdentity.clientId
      }
      {
        name: 'AZURE_CLIENT_ID'
        value: userAssignedManagedIdentity.clientId
      }
      {
        name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
        value: !empty(applicationInsightsName) ? applicationInsights.properties.ConnectionString : ''
      }
      {
        name: 'AZURE_OPENAI_ENDPOINT'
        value: azureOpenAiEndpoint
      }
      {
        name: 'AZURE_FOUNDRY_ENDPOINT'
        value: azureFoundryEndpoint
      }
      {
        name: 'AZURE_OPENAI_API_VERSION'
        value: openAiApiVersion
      }
      {
        name: 'AZURE_OPENAI_GPT_LIVE_DEPLOYMENT'
        value: gptLiveDeploymentName
      }
      {
        name: 'AZURE_OPENAI_RESPONSES_DEPLOYMENT'
        value: responsesDeploymentName
      }
      {
        name: 'MICROSOFT_DECISION_DEPLOYMENT'
        value: decisionDeploymentName
      }
      {
        name: 'AZURE_OPENAI_EMB_DEPLOYMENT'
        value: embeddingDeploymentName
      }
      {
        name: 'ASPIRE_DASHBOARD_ENDPOINT'
        value: otlpEndpoint
      }
      {
        name: 'TELEMETRY_SCENARIO'
        value: 'console,application_insights,aspire_dashboard'
      }
    ]
    targetPort: containerPort
  }
}

resource applicationInsights 'Microsoft.Insights/components@2020-02-02' existing = if (!empty(applicationInsightsName)) {
  name: applicationInsightsName
}

output SERVICE_BACKEND_IDENTITY_NAME string = identityName
output SERVICE_BACKEND_IMAGE_NAME string = backend.outputs.imageName
output SERVICE_BACKEND_NAME string = backend.outputs.name
output SERVICE_BACKEND_URI string = backend.outputs.uri
output SERVICE_BACKEND_PRINCIPAL_ID string = backend.outputs.principalId
