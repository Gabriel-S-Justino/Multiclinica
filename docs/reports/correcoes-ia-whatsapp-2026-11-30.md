# Correções das integrações de IA e WhatsApp

30 de novembro de 2026. Continuação da [revisão das integrações](revisao-ia-whatsapp-2026-11-30.md).

## Antes e depois

| Ponto revisado | Antes | Depois |
|---|---|---|
| Bloqueio da agenda durante chamadas externas | O worker mantinha o bloqueio da agenda da clínica enquanto aguardava IA ou Meta. | A chamada de IA ocorre entre duas transações do fluxo. O resultado depende da mesma mensagem, conversa e versão de configuração ao ser aplicado. O envio usa bloqueios nos registros envolvidos. |
| Paginação de números na Meta | A verificação procurava o número apenas nos primeiros cem resultados. | A busca percorre cursores com limites de páginas e de tempo. O destino permanece no Graph API oficial. |
| Sinal de vida e distribuição da fila | O heartbeat era atualizado no início do ciclo, antes de processar lotes inteiros de cada canal. | O worker verifica o heartbeat entre operações e durante a espera. Os canais se alternam a cada rodada de processamento. |
| Alerta de token recusado | Uma recusa dos últimos sete dias podia continuar aparecendo após a troca ou verificação do token. | Cada tentativa registra a versão das credenciais e o horário. O alerta considera a versão atual e tentativas posteriores à última verificação bem-sucedida. |
| Tamanho das respostas externas | A resposta era carregada por inteiro antes da validação de conteúdo. | A leitura HTTP interrompe respostas acima de 64 KiB. O prazo total cobre a recepção do corpo, inclusive respostas que chegam aos poucos. |

## Consistência durante a chamada de IA

O processamento identifica a necessidade de classificação dentro da transação habitual. Essa transação é revertida antes da chamada externa. A classificação usa apenas o texto já aprovado pelo filtro de menu.

Durante a chamada, o worker protege os registros de configuração, canal, clínica, contato, sessão e estado da conversa. Ao retomar o fluxo, confere a identidade da mensagem e da sessão, a versão da conversa e a versão verificada da configuração. Um resultado que perdeu essas condições segue para a resposta local de contingência.

As mutações de agendamento continuam usando o bloqueio de agenda e as validações já existentes. A verificação de credenciais de IA também passou a usar o bloqueio da configuração, com nova validação da autorização ao terminar.

## Consistência no envio pelo WhatsApp

A seleção da próxima mensagem e a preparação da fila continuam em uma transação curta. A transação que chama a Meta protege o envio selecionado e os registros usados para autorizá-lo. Para avisos de remarcação, isso inclui a consulta e o vínculo verificado do contato com o paciente.

Uma pausa, revogação de consentimento, alteração da consulta ou troca das credenciais envolvidas pode aguardar a chamada já autorizada terminar. Agendamentos independentes podem adquirir o bloqueio da agenda durante essa chamada. Essa coordenação preserva a ordem entre autorização e envio.

O bloqueio de contato passa por uma função SQL restrita à clínica da transação. O papel de runtime continua com suas permissões de leitura e inserção em contatos. A função permite manter o bloqueio necessário durante o envio.

## Paginação e respostas dos provedores

A verificação usa o cursor `after` de cada página, com até cinquenta páginas e um orçamento de quinze segundos para a verificação do número e sua conta. Um cursor ausente, inválido ou repetido encerra a tentativa com erro controlado. O código reconstrói a chamada no endereço oficial a cada página.

A camada HTTP compartilhada atende às consultas de verificação da Meta e às chamadas de envio e IA. Ela limita o corpo descomprimido a 64 KiB, fecha a resposta ao interromper a leitura e preserva cabeçalhos necessários, como `Retry-After`. Respostas comprimidas passam por uma única descompressão.

Falhas na IA continuam pelo menu local. Uma falha de transporte durante o envio ao WhatsApp mantém o tratamento de entrega desconhecida quando há possibilidade de a Meta já ter recebido a mensagem.

## Migração e publicação

A migração `0017_dispatch_credentials` acrescenta `config_version` e `attempted_at` a `message_dispatches` e cria a função `lock_messaging_contact`. As colunas aceitam valores nulos, permitindo a leitura dos envios anteriores. Falhas históricas sem identificação de versão permanecem no total de falhas e deixam de determinar o alerta sobre a credencial atual.

Antes de atualizar a API e o worker, aplique `alembic upgrade head` pelo processo de migração, usando as credenciais administrativas próprias dessa operação. O worker continua usando o papel de runtime.

As versões de produção conferidas no relatório anterior estavam em `0016` e no commit `6c68084`. As correções foram publicadas no commit `51857edc7d03450547046a2362a2d599a276ca16`, na branch `main`.

## Publicação em produção

Em 30 de novembro de 2026, a migração foi validada primeiro em uma cópia isolada da branch de produção da Neon. As instruções de atualização foram extraídas diretamente da função `upgrade` da revisão Alembic `0017`, executadas pelo papel `clinic_migrator` em uma transação e acompanhadas da atualização de `alembic_version`. A transação conferiu a revisão anterior `0016` sob bloqueio antes de aplicar as alterações. A cópia temporária foi removida após a validação.

Depois, o mesmo conjunto de instruções foi aplicado em produção antes da publicação do código no GitHub.

| Componente | Publicação confirmada |
|---|---|
| Banco Neon | `alembic_version` em `0017`, com as duas novas colunas e a função de bloqueio de contato |
| API Vercel | Deployment `dpl_DeLbRoGiXojqVoRt8Xr9Z9JH5grA`, do commit `51857ed`, pronto e associado ao domínio de produção |
| Worker Railway | Deployment `c50776e1-2a97-4849-834e-7c9dfb2c086c`, do mesmo commit, ativo e com inicialização confirmada nos logs |
| Saúde da API | `/v1/health` e `/v1/ready` retornaram HTTP 200 com `status` igual a `ok` |
| Heartbeat | Às 15h52min20s, horário de Fortaleza, o banco registrava sinal do worker às 15h52min16s |

Na conferência de produção havia zero canais ativos de WhatsApp e zero configurações de IA com a versão atual verificada. A homologação com mensagens reais permanece dependente da configuração e das credenciais de cada clínica.

## Verificação

Os testes cobrem a obtenção do bloqueio de agenda durante chamadas externas, a proteção das credenciais e do consentimento, a rejeição de respostas de IA após mudanças de configuração ou conversa, o isolamento do bloqueio de contato entre clínicas, o alerta após troca e verificação de credenciais, a paginação da Meta, a alternância dos canais e o limite de resposta HTTP.

Na execução completa da versão final, 224 testes passaram e um teste de autenticação por MFA falhou. A falha ocorreu no login da recepção do cenário `test_http_tenant_professional_idor_and_cursor_scope`. Esse cenário passou na repetição, junto com as duas variações de `test_invited_user_activates_in_portal_with_mfa`, que havia apresentado uma falha em uma execução anterior. O comportamento observado é intermitente. O código de autenticação da aplicação permaneceu fora das alterações desta entrega.

| Verificação | Resultado |
|---|---|
| Suíte completa, 225 testes | 224 aprovados e uma falha de MFA no cenário descrito acima |
| Repetição dos três cenários de MFA envolvidos | Três aprovados |
| Regressões das integrações na execução completa | Aprovadas |
| Migração com dados existentes, downgrade até a base e nova atualização até `0017` | Aprovados em PostgreSQL 19 temporário |
| Ruff e formatação dos arquivos alterados | Aprovados |
| Mypy | Aprovado, 72 arquivos |
| Conferência do diff | Aprovada |

As evidências locais estão em `.local/correcoes-full-pytest.xml`, `.local/correcoes-verificacao.log` e `.local/correcoes-reteste.log`. Os provedores externos foram simulados nos testes. A homologação com credenciais reais continua dependente da configuração de cada clínica.
