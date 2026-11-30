# Voz Studio AI

MVP self-hosted em português brasileiro. O repositório implanta o estúdio web, API FastAPI, worker assíncrono, serviço Chatterbox PT-BR, PostgreSQL, Redis e RustFS no mesmo projeto Compose do EasyPanel.

## Estado e escopo

A plataforma implementa síntese PT-BR em CPU, referência vocal por geração (zero-shot), fila com estado persistido, armazenamento privado compatível com S3, autenticação Basic via proxy, OpenAPI, histórico e controles do checkpoint: `exaggeration`, `temperature` e `cfg_weight`. O limite é de 3.000 caracteres por geração; o TTS divide o texto em trechos de até 280 caracteres e os reúne com pausas curtas. A voz pode manter o ritmo natural do modelo, receber ajuste manual de velocidade entre 0,75× e 1,25× ou estimar o ritmo médio da amostra vocal usando sua transcrição. O worker aplica FFmpeg com preservação de tom e guarda o WAV original para comparação. Os arquivos gerados mantêm o watermarker nativo Perth.

A referência vocal é usada na inferência e não treina um modelo. O ritmo da referência é estimado com base na transcrição e duração total da amostra, portanto inclui pausas e não replica cada variação de fala. O serviço TTS em CPU pode levar alguns minutos; os pesos ficam no volume persistente `chatterbox_models`.

## Deploy no EasyPanel

A implantação de produção mantém todos os serviços do Voz Studio dentro do projeto `vozstudio`: `web`, `api`, `worker`, `tts`, `postgres`, `redis` e `storage`. O serviço `worker` instala FFmpeg. Banco, Redis, arquivos e cache dos modelos usam volumes nomeados e exclusivos do projeto. Não publique portas de PostgreSQL, Redis, API, TTS ou storage.

## Backup e restauração

Faça dump do PostgreSQL e backup dos volumes `audio_data`, `chatterbox_models`, `postgres_data` e `redis_data` antes de atualizar ou excluir o serviço Compose. O dump de banco pode ser feito com `pg_dump`; restaure com `psql` para uma instância PostgreSQL vazia. O cache de modelos pode ser reconstruído, mas os objetos de áudio não.

## Atualização e rollback

Atualize o código na branch `main` e acione Deploy no Compose do EasyPanel. Para rollback, reverta o commit e faça novo Deploy. Não altere nomes dos volumes em produção.

## Licenças

O código Chatterbox e o checkpoint PT-BR declaram MIT. A imagem RustFS declara Apache-2.0. Consulte as licenças originais antes de redistribuir.
