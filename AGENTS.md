# SDRS Manager — Guia para o Agente

## Stack
- Backend: Python 3.11, FastAPI, pyVmomi, httpx
- Frontend: HTML/Tailwind CSS CDN, Vanilla JS, Material Symbols
- Container: Docker Compose (ubuntu:22.04 base)
- vCenter: 8.0.3 — API REST em /api e SDK SOAP via pyVmomi

## Convenções
- Variáveis de ambiente para credenciais: VCENTER_HOST, VCENTER_PORT, VCENTER_USER, VCENTER_PASS, VCENTER_VERIFY_SSL
- NUNCA hardcode credenciais em código
- Funções de API sempre tipadas com Pydantic models
- Endpoints REST no padrão /api/v1/...
- Toda função que chama vCenter deve tratar SessionExpiredException e renovar token

## Estrutura de Pastas
sdrs-manager/
├── backend/
│   ├── main.py          # FastAPI app
│   ├── vcenter.py       # Conexão e sessão com vCenter
│   ├── sdrs.py          # Lógica de SDRS (clusters, recomendações)
│   ├── models.py        # Pydantic schemas
│   └── config.py        # Configurações via env vars
├── frontend/
│   └── sdrs-manager.html  # SPA em HTML/Tailwind
├── docker-compose.yml
└── AGENTS.md

## Regras de Segurança
- Princípio do menor privilégio: usuário de serviço read-only para consulta
- Exigir confirmação explícita antes de executar Storage vMotion
- Logar todas as operações de mutação com timestamp e usuário

## Arquitetura da Aplicação
[vCenter 8.0.3]
    ↕ pyVmomi (SDK SOAP) + REST API /api
[FastAPI Backend — Python 3.11]
    ├── GET  /api/v1/clusters
    ├── GET  /api/v1/clusters/{id}/recommendations
    ├── POST /api/v1/recommendations/{key}/apply
    ├── POST /api/v1/recommendations/{key}/ignore
    └── GET  /api/v1/health
    ↕ HTTP (fetch API)
[Frontend — HTML/Tailwind SPA]
    ├── Dashboard (KPIs + gráfico de latência)
    ├── Datastore Clusters (tabela com status SDRS)
    └── Recomendações (tabela com Aprovar/Ignorar)
    ↕ Docker Compose
[Container único — porta 8000]

## Decisões Técnicas Importantes
- pyVmomi vs REST API: para recomendações SDRS, use pyVmomi (SOAP SDK)
- Autenticação: renove sessão automaticamente ao capturar vim.fault.NotAuthenticated
- Cache: use cache em memória com TTL de 60 segundos para métricas de datastore
