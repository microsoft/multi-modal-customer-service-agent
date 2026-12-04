@description('The location used for all deployed resources')
param location string = resourceGroup().location

@description('Tags that will be applied to all resources')
param tags object = {}

@description('Name of the app')
param serviceName string = 'frontend'

@description('Internal backend service URL proxied by the same-origin BFF')
param backendInternalUrl string

@description('Entra ID client ID exposed via /config.json for SPA sign-in')
param entraClientId string = ''

@description('Entra ID tenant ID exposed via /config.json')
param entraTenantId string = ''

@description('Entra ID API scope requested by the SPA')
param entraScope string = ''

@description('Enable Azure Container Apps EasyAuth with Entra ID on the frontend ingress')
param enableEasyAuth bool = false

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

@description('Specifies if the resource exists')
param exists bool

type managedIdentity = {
  resourceId: string
  clientId: string
}

@description('Unique identifier for user-assigned managed identity.')
param userAssignedManagedIdentity managedIdentity

@description('Container Port')
param containerPort int = 3000

module frontend '../core/host/container-app-upsert.bicep' = {
  name: 'frontendContainerApp'
  params: {
    name: serviceName
    location: location
    tags: union(tags, { 'azd-service-name': serviceName })
    identityName: identityName
    imageName: imageName
    exists: exists
    external: true
    containerAppsEnvironmentName: containerAppsEnvironmentName
    containerRegistryName: containerRegistryName
    probes: [
      {
        type: 'Liveness'
        httpGet: {
          path: '/health'
          port: containerPort
        }
        initialDelaySeconds: 5
        periodSeconds: 30
      }
    ]
    env: [
      {
        name: 'AZURE_MANAGED_IDENTITY_CLIENT_ID'
        value: userAssignedManagedIdentity.clientId
      }
      {
        name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
        value: !empty(applicationInsightsName) ? applicationInsights.properties.ConnectionString : ''
      }
      {
        name: 'BACKEND_INTERNAL_URL'
        value: backendInternalUrl
      }
      {
        name: 'AUTH_MODE'
        value: 'entra'
      }
      {
        name: 'ENTRA_CLIENT_ID'
        value: entraClientId
      }
      {
        name: 'ENTRA_TENANT_ID'
        value: entraTenantId
      }
      {
        name: 'ENTRA_SCOPE'
        value: entraScope
      }
    ]
    targetPort: containerPort
  }
}

resource frontendContainerApp 'Microsoft.App/containerApps@2023-05-02-preview' existing = {
  name: serviceName
  dependsOn: [
    frontend
  ]
}

resource frontendAuthConfig 'Microsoft.App/containerApps/authConfigs@2023-05-02-preview' = if (enableEasyAuth && !empty(entraClientId) && !empty(entraTenantId)) {
  parent: frontendContainerApp
  name: 'current'
  properties: {
    platform: {
      enabled: true
    }
    globalValidation: {
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          openIdIssuer: '${environment().authentication.loginEndpoint}${entraTenantId}/v2.0'
          clientId: entraClientId
        }
      }
    }
  }
}

resource applicationInsights 'Microsoft.Insights/components@2020-02-02' existing = if (!empty(applicationInsightsName)) {
  name: applicationInsightsName
}

output SERVICE_FRONTEND_IDENTITY_NAME string = identityName
output SERVICE_FRONTEND_IMAGE_NAME string = frontend.outputs.imageName
output SERVICE_FRONTEND_NAME string = frontend.outputs.name
output SERVICE_FRONTEND_URI string = frontend.outputs.uri
