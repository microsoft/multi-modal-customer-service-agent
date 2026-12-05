metadata description = 'Provisions Azure Managed Redis (Balanced_B0) with Entra ID auth and TLS 1.2+.'

param name string
param location string = resourceGroup().location
param tags object = {}

@description('SKU for Azure Managed Redis')
param skuName string = 'Balanced_B0'

@description('Object ID (principalId) of the User-Assigned Managed Identity granted Data Owner access')
param managedIdentityPrincipalId string

resource redisCluster 'Microsoft.Cache/redisEnterprise@2025-04-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: skuName
  }
  properties: {
    minimumTlsVersion: '1.2'
  }
}

resource defaultDatabase 'Microsoft.Cache/redisEnterprise/databases@2025-04-01' = {
  parent: redisCluster
  name: 'default'
  properties: {
    clientProtocol: 'Encrypted'
    port: 10000
    clusteringPolicy: 'EnterpriseCluster'
    evictionPolicy: 'VolatileLRU'
    accessKeysAuthentication: 'Disabled'
  }
}

resource managedIdentityAccess 'Microsoft.Cache/redisEnterprise/databases/accessPolicyAssignments@2025-04-01' = {
  parent: defaultDatabase
  name: 'backendIdentityAccess'
  properties: {
    accessPolicyName: 'default'
    user: {
      objectId: managedIdentityPrincipalId
    }
  }
}

output hostName string = redisCluster.properties.hostName
output port int = defaultDatabase.properties.port
output id string = redisCluster.id
output name string = redisCluster.name
