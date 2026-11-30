Warning: truncated output (original token count: 629)
Total output lines: 29

# Voz Studio AI

MVP self-hosted em português brasileiro. O repositório implanta o estúdio web, API FastAPI, worker assíncrono, serviço Chatterbox PT-BR, PostgreSQL, Redis e RustFS no mesmo projeto Compose do EasyPanel.

## Estado e escopo

Esta primeira entrega implementa síntese PT-BR em CPU, referência vocal por geração (zero-shot), fila com estado persistido, armazenamento privado S3-compatible, autenticação Basic via proxy, OpenAPI, histórico de tarefas e controles oficiais do checkpoint: `exaggeration`, `temperature` e `cfg_weight`. O TTS limita o texto a 300 caracteres conforme a demo oficial PT-BR. Os arquivos gerados mantêm o watermarker nativo Perth.

Ainda não implementa contas/roles multiusuário, editor de waveform, presets de interpretação, normalização linguística, controle de velocidade, masterização/exportação avançada, backups agendados, testes de segurança e integração n8n/webhooks. A referência vocal é usada na inferência e não treina …129 tokens truncated…th. Não publique portas de PostgreSQL, Redis, API, TTS ou storage.

O serviço `worker` instala FFmpeg. O banco, Redis, arquivos e cache dos modelos usam volumes nomeados. Os limites Compose começam conservadores e devem ser ajustados após benchmark no host.

## Backup e restauração

Faça dump do PostgreSQL e backup dos volumes `audio_data`, `chatterbox_models`, `postgres_data` e `redis_data` antes de atualizar ou excluir o serviço Compose. O dump de banco pode ser feito com `pg_dump`; restaure com `psql` para uma instância PostgreSQL vazia. O cache de modelos pode ser reconstruído, mas os objetos de áudio não.

## Atualização e rollback

Atualize o código na branch `main` e acione Deploy no Compose do EasyPanel. Para rollback, reverta o commit e faça novo Deploy. Não altere nomes dos volumes em produção.

## Licenças

O código Chatterbox e o checkpoint PT-BR declaram MIT. A imagem RustFS declara Apache-2.0. Consulte as licenças originais antes de redistribuir.


