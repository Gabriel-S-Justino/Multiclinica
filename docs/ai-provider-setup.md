# Configuração e homologação da IA

A IA é opcional e começa desligada. Em **Integrações**, selecione o provedor, cole uma chave emitida para essa conta e informe o identificador exato do modelo de texto. **Salvar e verificar** envia a frase fictícia “Voltar ao menu” e exige a classificação de menu com confiança de pelo menos 80%, sem pedido de esclarecimento. O teste e o atendimento usam o mesmo prazo de cinco segundos. Essa chamada pode consumir créditos na conta do provedor.

OpenAI, Anthropic (Claude com chave de workspace), Google Gemini e OpenRouter aparecem inicialmente no seletor. Para cadastrar outra empresa, configure a variável abaixo com o mesmo valor na API e no worker, e reinicie ambos. Cada entrada contém um nome único e a URL base HTTPS de confiança. A clínica então seleciona esse nome no portal. Ao mudar de provedor, informe a chave e revise o aceite dos termos.

~~~dotenv
AI_EXTRA_ENDPOINTS='{"meu-provedor":"https://ia.example.org/v1"}'
~~~

O adaptador acrescenta /chat/completions à URL, autentica com Bearer e usa o modelo informado pela clínica. O serviço precisa receber mensagens de texto e devolver choices[0].message.content com a classificação em JSON e usage.total_tokens para o registro de consumo. Para APIs com outro protocolo ou autenticação, cadastre um gateway que faça essa tradução. Modelos exclusivos de imagem ou áudio não executam a classificação de texto.

Para habilitar o classificador, informe as referências da política de dados e do contrato, defina o limite mensal e o limite por conversa e marque **Usar IA para interpretar opções do menu**. O limite por conversa deve caber no mensal. Cada tentativa concluída ou com falha conta como uma interpretação; o consumo em tokens é registrado separadamente. Reservas interrompidas são liberadas após cinco minutos, quando houver outra tentativa. Defina também limites de gastos na conta da clínica: uma chamada interrompida ainda pode ser cobrada pelo provedor.

O executor encaminha apenas frases compostas por palavras do vocabulário de atendimento, sem pontuação, junto com as opções de classificação. Mensagens com termos fora do vocabulário seguem pelo menu local. O filtro reduz a exposição e não garante anonimização. A política da clínica precisa cobrir esse tratamento antes de habilitar IA com pacientes. Para OpenAI o adaptador pede `store: false`; confirme as condições de retenção da conta com o provedor.

A IA pode abrir o menu, mostrar serviços ou encaminhar para atendimento humano. A confirmação e as mudanças de agendamento passam pelo fluxo normal. Em caso de falha, saída inválida, baixa confiança ou cota insuficiente, o atendimento continua com as opções do menu. Prompts e respostas do provedor não entram no registro de consumo.

Homologue com frases fictícias que representem cada intenção, entradas bloqueadas e respostas inválidas. Registre o modelo testado e o resultado. O teste automatizado usa resposta simulada. O teste real depende da chave e do modelo da clínica.

[OpenAI Docs: Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [Controles de dados da API](https://developers.openai.com/api/docs/guides/your-data) · [Compatibilidade do Claude](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk) · [Compatibilidade do Gemini](https://ai.google.dev/gemini-api/docs/openai) · [API do OpenRouter](https://openrouter.ai/docs/api/reference/overview)

Uma configuração antiga sem endereço registrado requer confirmação do destino, chave e novo aceite antes de voltar a processar mensagens. Isso também se aplica quando o endereço de um provedor personalizado muda. Alterar apenas os limites mantém a verificação. Uma chamada já entregue ao provedor não pode ser recolhida ao desligar a IA.

Falhas de acesso ou de modelo pausam as chamadas automáticas daquela versão
por cinco minutos. Três falhas consecutivas do provedor pausam as chamadas por
um minuto. Durante a pausa o menu local continua disponível e novas tentativas
não reservam cota. O painel mostra o motivo da falha recente. Uma nova
verificação que confirma a recusa da chave invalida a verificação salva.
