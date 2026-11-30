# Revisão das integrações de IA e WhatsApp

Revisão de 30 de novembro de 2026, sobre o commit `6c680843aee78611c446c6549fa5c688742c77e5` da branch `main`.

As correções posteriores estão descritas no [relatório de correções](correcoes-ia-whatsapp-2026-11-30.md). Os achados abaixo registram a situação da versão revisada.

## Resultado da ativação em produção

| Componente | Antes da intervenção | Resultado conferido |
|---|---|---|
| Banco Neon | Alembic já registrava `0016` | Conferidas as colunas da `0014` e a possibilidade de `last_inbound_at` nulo. A versão `0016` inclui as migrações anteriores. |
| API Vercel | Deployment de produção já correspondia ao commit revisado | `/v1/health` e `/v1/ready` responderam HTTP 200. Nova consulta a `/v1/ready` após a atualização do worker também respondeu 200. |
| Worker Railway | Deployment ativo `45e55bfd`, com a versão dos avisos de remarcação de cinco dias antes | Publicado o último commit da `main`. Deployment `d1ed5198-6b69-41c5-be72-4cfd886d1938` ativo, associado ao commit `6c68084`. |
| Inicialização do worker | Processo anterior online | Logs da nova versão registraram “Processador de mensagens iniciado” e a execução da manutenção. |
| Comunicação com o banco | Heartbeat da versão anterior | Às 15h09min33s, horário de Fortaleza, o banco registrava heartbeat da nova execução às 15h09min29s. |

O serviço fica na Railway, no projeto `multiclinica-worker`, com o nome `processador-whatsapp`. Usa `Dockerfile.worker` e uma réplica. O painel mostrou política de reinício `on failure`, com dez tentativas.

[Abrir o serviço na Railway](https://railway.com/project/a422ffda-c129-4874-9452-b568b13b2c8e/service/4896d9a7-af01-4eb1-8533-a9f5c91ab198)

## Limite da validação de produção

A consulta agregada ao banco de produção encontrou zero canais ativos, zero configurações de WhatsApp e zero configurações de IA com a versão atual verificada. Havia zero envios em andamento. Portanto, a infraestrutura e o esquema estão prontos, e a homologação com um número real continua pendente de configuração da clínica.

A conclusão sobre inicialização e acesso ao banco vem do deployment e do heartbeat. A entrega a um telefone e a aceitação de credenciais por provedores reais continuam sem confirmação nesta revisão. A aprovação do template `consulta_remarcada`, em `pt_BR`, precisa ser conferida na conta Meta utilizada pela clínica.

## Achados por prioridade

### P2 — Chamadas externas seguram o bloqueio da agenda da clínica

`lock_channel`, em `backend/application/messaging_worker.py`, adquire `public.lock_schedule` por clínica. O processamento mantém esse bloqueio durante a interpretação pela IA. O envio também o mantém enquanto aguarda a Meta. Os prazos das chamadas são de cinco e sete segundos, respectivamente.

Uma resposta lenta pode fazer agendamentos, remarcações e alterações de integração da mesma clínica aguardarem a chamada externa. A espera cresce com a fila e com o processamento sequencial do worker. O bloqueio também garante a ordem entre autorização, revogação e envio, de modo que sua alteração exige preservar essa garantia.

Recomendação de engenharia — usar coordenação mais específica por sessão ou envio, com validação transacional de consentimento, versão da configuração e estado da consulta. Validar concorrência entre revogação, remarcação e envio antes de publicar uma mudança.

Referências de código — `backend/application/messaging_worker.py`, linhas 41, 140, 258, 387 e 479, e `backend/application/messaging_intent.py`.

### P2 — Verificação de número consulta apenas a primeira página da Meta

Em `Integrations.verify`, a consulta a `/{account_id}/phone_numbers` pede cem resultados e procura o número apenas no campo `data` dessa resposta. O código ignora os cursores de paginação.

Se o número estiver em uma página seguinte, o cadastro pode retornar `phone_not_in_account` mesmo com os dados corretos. O impacto depende do tamanho da conta WhatsApp Business.

Recomendação de engenharia — percorrer os cursores com limite de páginas e prazo total, mantendo o destino restrito ao Graph API oficial e encerrando a busca quando encontrar o número.

Referência de código — `backend/application/integrations.py`, linhas 547 a 557.

### P2 — Worker ocupado pode aparecer como fora do ar

O heartbeat é gravado no início do ciclo externo. Depois disso, o worker processa os canais sequencialmente, com até cinquenta operações de entrada e cinquenta de saída por canal no valor padrão. A tela considera o heartbeat vencido após dois minutos.

Com fila suficiente e chamadas lentas, o processo pode permanecer em execução por mais de dois minutos antes de atualizar o heartbeat. A tela pode mostrar indisponibilidade durante processamento normal. Canais posteriores também aguardam os anteriores. O heartbeat atual identifica o processo pelo nome e pelo horário, sem registrar a versão executada.

Recomendação de engenharia — atualizar o heartbeat durante lotes ou em tarefa independente, aplicar rodízio entre canais e mostrar separadamente o atraso da fila. Registrar a versão do deployment ajuda a diagnosticar atualizações futuras.

Referências de código — `backend/messaging_cli.py`, linhas 63 e 79 a 83, `backend/application/integrations.py`, linhas 70 e 151, e `backend/application/maintenance.py`, linhas 14 a 22.

### P2 — Alerta de token recusado pode continuar após a correção

`credentials_rejected` depende da existência de envios com erro `provider_unauthorized` nos últimos sete dias. A consulta considera o canal e o período, sem vincular o erro à versão atual das credenciais ou a uma verificação posterior bem-sucedida.

Depois de corrigir e verificar o token, o portal pode continuar informando que a Meta recusou as credenciais até que o erro saia da janela de sete dias. Isso pode levar a trocas de token desnecessárias durante a operação.

Recomendação de engenharia — relacionar o diagnóstico à versão das credenciais e ao instante da última verificação ou envio bem-sucedido, preservando o histórico de falhas para consulta.

Referência de código — `backend/application/integrations.py`, linhas 136 a 163.

### P3 — Resposta HTTP é carregada inteira antes da validação de tamanho

`post_json` aguarda `client.post`, que carrega a resposta em memória. Em seguida, o adaptador de IA interpreta o JSON e verifica o limite de 4.096 caracteres do conteúdo.

Um provedor configurado que responda com um corpo muito grande pode consumir memória excessiva antes dessa validação. O timeout limita a duração da espera. O código atual permite analisar esse risco de defesa em profundidade, e esta revisão não executou uma simulação de esgotamento de memória.

Recomendação de engenharia — limitar os bytes recebidos durante a leitura HTTP e manter a resposta local de contingência quando o provedor exceder o limite.

Referências de código — `backend/infrastructure/http_deadline.py`, linha 44, e `backend/infrastructure/chat_intent.py`, linhas 83 a 88.

## Integração de IA

O código aceita provedores cadastrados no backend, com endpoints HTTPS e modelos configuráveis. Existem endereços incorporados para OpenAI, Anthropic, Gemini e OpenRouter. Outros serviços dependem de `AI_EXTRA_ENDPOINTS` e de compatibilidade com o protocolo usado pelo adaptador.

A operação usa classificação de intenções de menu. O adaptador exige uma resposta JSON válida, intenção permitida, confiança suficiente e `usage.total_tokens` inteiro. Serviços com protocolos diferentes ou respostas sem esses campos precisam de adaptação. A compatibilidade deve ser homologada por provedor e modelo.

Foram conferidos os seguintes controles no código e nos testes existentes.

- Credenciais cifradas no armazenamento e respostas de configuração com dados sensíveis mascarados.
- Cadastro e alteração protegidos por autorização de administrador e autenticação recente.
- Endpoint vinculado à credencial e ao aceite, com nova verificação exigida quando necessário.
- Atendimento com IA condicionado à configuração habilitada e à versão verificada.
- Filtro de vocabulário antes de encaminhar texto ao provedor.
- Validação da intenção retornada e continuidade pelo menu local em falhas.
- Reserva transacional de cota e registro do consumo informado pelo provedor.
- Timeout de chamada, redirecionamentos desabilitados e cabeçalhos de credenciais enviados ao endpoint configurado.

A chave passa pelo formulário do administrador durante seu cadastro e é encaminhada à API. O backend a utiliza nas chamadas ao provedor. O controle de cota limita interpretações conforme a configuração da aplicação. A conferência de gastos efetivos também depende do painel do provedor.

## Integração de WhatsApp

Foram examinados cadastro, verificação, provisionamento, ativação, recebimento do webhook, processamento de fila, consentimento, envio, callbacks e avisos de remarcação.

- A assinatura do webhook é conferida sobre os bytes recebidos com HMAC e comparação de tempo constante.
- A fila e as sessões mantêm identificação de canal, ordenação e proteção contra processamento duplicado.
- O processamento verifica consentimento e estado atual antes de enviar.
- Credenciais e versão do Graph API são validadas no cadastro e no uso.
- Falhas de conexão e limites do provedor têm tratamento para novas tentativas.
- Respostas ambíguas seguem para estado de entrega desconhecida, evitando um reenvio automático que possa duplicar a mensagem.
- Callbacks permitem reconciliar o estado de entrega.
- Avisos de remarcação usam texto dentro da janela permitida e o template `consulta_remarcada` fora dela.
- A mensagem de remarcação deriva dos dados da consulta, com médico, dia e horário.

Os testes automatizados usam provedores simulados. O funcionamento com a conta Meta de cada clínica depende de token, permissões, número, webhook e aprovação de template válidos.

## Validações realizadas

| Verificação | Resultado |
|---|---|
| Backend com PostgreSQL temporário, pelo fluxo `scripts.run_integration` | 211 testes, zero falhas, zero erros, zero ignorados |
| Evidência local da execução | `.local/pytest.xml`, gerado em 30 de novembro de 2026 |
| Testes de frontend | 18 testes aprovados |
| Build de frontend, incluindo TypeScript | Aprovado |
| Ruff em backend, testes e scripts | Aprovado |
| Mypy em backend | Aprovado, 71 arquivos |
| Esquema real de produção | Revisão `0016` e estrutura da `0014` conferidas por leitura |
| API real de produção | HTTP 200 em health e readiness |
| Worker real de produção | Deployment ativo no commit revisado, inicialização e heartbeat conferidos |

## Documentação atualizada nesta revisão

O guia `docs/worker-deployment.md` agora identifica o serviço de produção e orienta a migração até o head compatível com a versão publicada. Este relatório registra os achados e a intervenção operacional. Os achados de código acima permanecem pendentes de implementação.

O painel da Railway exibiu uma conta em período de avaliação, com indicação de quatorze dias ou US$ 4,46 restantes no momento da consulta. A continuidade da hospedagem depende das condições e do saldo da conta.
