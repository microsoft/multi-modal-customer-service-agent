@description('The location used for all deployed resources')
param location string = resourceGroup().location

@description('Tags that will be applied to all resources')
param tags object = {}

@description('The AI Service Account SKU')
param accountSku string = 'S0'

@description('Name of the Foundry Hub')
param foundryHubName string = 'foundryHub'

@description('Name of the Cognitive Services account')
param cognitiveServicesAccountName string = foundryHubName

@description('Name of the GPT-Live voice model deployment')
param gptLiveModelDeploymentName string = 'gpt-live-1'

@description('Version of the GPT-Live voice model deployment')
param gptLiveModelVersion string = '2026-09-10'

@description('SKU for the GPT-Live model deployment')
param gptLiveSkuName string = 'DataZoneStandard'

@description('Capacity for the GPT-Live model deployment')
param gptLiveCapacity int = 5

@description('Name of the Responses API backend model deployment')
param responsesModelDeploymentName string = 'gpt-6.2-sol'

@description('Version of the Responses API backend model deployment')
param responsesModelVersion string = '2026-11-17'

@description('SKU for the Responses model deployment')
param responsesSkuName string = 'GlobalStandard'

@description('Capacity for the Responses model deployment')
param responsesCapacity int = 50

@description('Deployment name for Microsoft-Decision-1.1 (ARM deployment names cannot contain the reserved word Microsoft)')
param decisionModelDeploymentName string = 'decision-1-1'

@description('Version of the Microsoft Decision 1.1 deployment')
param decisionModelVersion string = '1'

@description('SKU for the Microsoft Decision 1.1 deployment')
param decisionSkuName string = 'DataZoneStandard'

@description('Capacity for the Microsoft Decision 1.1 deployment')
param decisionCapacity int = 50

@description('Deploy Microsoft-Decision-1 evaluation judge for azure-ai-evaluation SDK')
param deployDecisionEvalModel bool = false

@description('Deployment name for Microsoft-Decision-1 evaluation judge')
param decisionEvalModelDeploymentName string = 'decision-1'

@description('Name of the embedding model deployment')
param embeddingModelDeploymentName string = 'text-embedding-3-small'

@description('Version of the embedding model deployment')
param embeddingModelVersion string = '1'

@description('SKU for the embedding model deployment')
param embeddingSkuName string = 'Standard'

@description('Capacity for the embedding model deployment')
param embeddingCapacity int = 50

@description('Name of the AI Foundry Project')
param aiFoundryProjectName string = '${foundryHubName}-project'

@description('Display name for the AI Foundry Project')
param aiFoundryProjectDisplayName string = 'Voice Agent Multi Modal Workshop'

@description('Abbreviations to use for resource naming')
param abbrs object

var resourceToken = uniqueString(subscription().id, resourceGroup().id, cognitiveServicesAccountName)
var keyVaultName = '${abbrs.keyVaultVaults}${resourceToken}-ai'

// Cognitive Services account of kind AIServices with Entra-only auth (disableLocalAuth: true)
resource cognitiveServicesAccount 'Microsoft.CognitiveServices/accounts@2025-04-01-preview' = {
  name: cognitiveServicesAccountName
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: accountSku
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: cognitiveServicesAccountName
    disableLocalAuth: true
    allowProjectManagement: true
    publicNetworkAccess: 'Enabled'
  }
}

// Create the AI Foundry Project
resource aiProject 'Microsoft.CognitiveServices/accounts/projects@2025-04-01-preview' = {
  parent: cognitiveServicesAccount
  name: aiFoundryProjectName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    description: aiFoundryProjectDisplayName
  }
  tags: tags
}

// Sequential deployments to prevent ARM concurrency throttling on the account
resource gptLiveModelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-04-01-preview' = {
  parent: cognitiveServicesAccount
  name: gptLiveModelDeploymentName
  sku: {
    capacity: gptLiveCapacity
    name: gptLiveSkuName
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: gptLiveModelDeploymentName
      version: gptLiveModelVersion
    }
  }
  dependsOn: [
    aiProject
  ]
}

resource responsesModelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-04-01-preview' = {
  parent: cognitiveServicesAccount
  name: responsesModelDeploymentName
  sku: {
    capacity: responsesCapacity
    name: responsesSkuName
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: responsesModelDeploymentName
      version: responsesModelVersion
    }
  }
  dependsOn: [
    gptLiveModelDeployment
  ]
}

resource decisionModelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-04-01-preview' = {
  parent: cognitiveServicesAccount
  name: decisionModelDeploymentName
  sku: {
    capacity: decisionCapacity
    name: decisionSkuName
  }
  properties: {
    model: {
      format: 'Microsoft'
      name: 'Microsoft-Decision-1.1'
      version: decisionModelVersion
    }
  }
  dependsOn: [
    responsesModelDeployment
  ]
}

resource embeddingModelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-04-01-preview' = {
  parent: cognitiveServicesAccount
  name: embeddingModelDeploymentName
  sku: {
    capacity: embeddingCapacity
    name: embeddingSkuName
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: embeddingModelDeploymentName
      version: embeddingModelVersion
    }
  }
  dependsOn: [
    decisionModelDeployment
  ]
}

resource decisionEvalModelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-04-01-preview' = if (deployDecisionEvalModel) {
  parent: cognitiveServicesAccount
  name: decisionEvalModelDeploymentName
  sku: {
    capacity: decisionCapacity
    name: 'GlobalStandard'
  }
  properties: {
    model: {
      format: 'Microsoft'
      name: 'Microsoft-Decision-1'
      version: '1'
    }
  }
  dependsOn: [
    embeddingModelDeployment
  ]
}

module keyVault 'br/public:avm/res/key-vault/vault:0.6.1' = {
  name: keyVaultName
  params: {
    name: keyVaultName
    location: location
    tags: tags
    enableRbacAuthorization: true
  }
}

output cognitiveServicesAccountName string = cognitiveServicesAccount.name
output cognitiveServicesAccountId string = cognitiveServicesAccount.id
output cognitiveServicesEndpoint string = cognitiveServicesAccount.properties.endpoint
output azureOpenAiEndpoint string = 'https://${cognitiveServicesAccount.name}.openai.azure.com'
output azureFoundryEndpoint string = 'https://${cognitiveServicesAccount.name}.services.ai.azure.com'
output gptLiveModelDeploymentName string = gptLiveModelDeployment.name
output responsesModelDeploymentName string = responsesModelDeployment.name
output decisionModelDeploymentName string = decisionModelDeployment.name
output decisionEvalModelDeploymentName string = decisionEvalModelDeploymentName
output embeddingModelDeploymentName string = embeddingModelDeployment.name
