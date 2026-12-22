# Busca diária de editais — licenças de software

Todo dia, às **06:47 (horário de Brasília)**, o GitHub consulta automaticamente o
**PNCP — Portal Nacional de Contratações Públicas** e gera um relatório com os
**novos editais** cujo objeto envolve licenças/assinaturas de plataformas como
ChatGPT, Claude, Gemini, Perplexity, Google Workspace, Zoom, Microsoft 365 etc.

> Pela Lei 14.133/2021, todos os órgãos públicos (federais, estaduais e municipais)
> são obrigados a publicar suas contratações no PNCP, qualquer que seja o portal de
> disputa usado (Compras.gov.br, BLL, BNC, Licitanet, Portal de Compras Públicas etc.).
> Por isso, consultar o PNCP cobre praticamente todos os portais. O relatório traz o
> link do edital no PNCP **e** o link do portal de origem, onde a proposta é enviada.

### Outras fontes

- **Sebrae** ([Canal do Fornecedor](https://www.scf3.sebrae.com.br/PortalCf/Licitacoes)):
  o Sebrae segue regulamento próprio e publica pouco no PNCP. A busca lê todas as
  licitações em andamento do Sebrae Nacional e das unidades estaduais, aplica o mesmo
  filtro e a mesma análise (o edital e o termo de referência são baixados do portal).
- **Diários oficiais municipais** ([Querido Diário](https://queridodiario.ok.org.br)):
  busca nos diários das prefeituras avisos de licitação que citem as plataformas da
  lista principal. Aparecem numa seção própria, com o trecho e o link do
  diário (sem análise por IA, pois não há edital estruturado).
- SENAC, SENAI, SESC, SESI e SENAR: os departamentos regionais que fazem pregão
  eletrônico já publicam no PNCP e entram na busca normal.

Se uma fonte complementar estiver fora do ar, o relatório avisa e a busca segue com
as demais.

## Como o relatório chega até você

1. **Issue no GitHub (automático, sem configuração):** cada relatório vira uma
   *issue* na aba **Issues** deste repositório, com a etiqueta `editais`. O GitHub
   envia um e-mail de aviso para quem acompanha o repositório (botão **Watch** →
   *All Activity*).
2. **E-mail formatado (opcional, recomendado):** configure os segredos abaixo e o
   relatório chega direto na sua caixa de entrada.
3. **Histórico:** todos os relatórios ficam salvos na pasta [`relatorios/`](relatorios/).

O e-mail chega **todos os dias**. Nos dias sem edital novo com proposta aberta,
o assunto é "nenhum edital novo hoje (busca concluída…)", confirmando que a busca
rodou. Se a consulta ao PNCP falhar, o assunto avisa a FALHA. Se nenhum e-mail
chegar até o fim da manhã, a busca não rodou: veja a aba **Actions**.

O GitHub às vezes atrasa ou pula execuções agendadas. Por isso há horários
reserva (08:17, 10:17 e 13:17 de Brasília), que só rodam se a busca do dia ainda
não tiver sido feita. E como cada busca cobre os 2 últimos dias, um dia perdido é
recuperado no dia seguinte.

### Configurar o envio por e-mail (Gmail)

1. Na conta Google que vai **enviar** os e-mails, ative a verificação em duas etapas
   e crie uma **senha de app** em <https://myaccount.google.com/apppasswords>.
2. No GitHub, abra **Settings → Secrets and variables → Actions → New repository secret**
   e crie:

   | Nome            | Valor                                                     |
   |-----------------|-----------------------------------------------------------|
   | `SMTP_HOST`     | `smtp.gmail.com`                                          |
   | `SMTP_PORTA`    | `465`                                                     |
   | `SMTP_USUARIO`  | e-mail Gmail que envia (ex.: `empresa@gmail.com`)        |
   | `SMTP_SENHA`    | a senha de app de 16 letras gerada no passo 1             |
   | `EMAIL_DESTINO` | quem recebe (vários separados por vírgula)                |

## Análise de cada edital (IA)

Além das plataformas da lista, a busca separa **todo edital de plataforma,
software, licença, assinatura ou acesso a sistema**. Editais de WhatsApp /
WhatsApp Business (plataforma, automação, robôs) ficam de fora, pois a empresa não
fornece essa plataforma. Para cada edital, a análise:

1. lê o edital/termo de referência no PNCP;
2. identifica o produto pedido e o fabricante;
3. diz se ele pode ser comprado direto no site do fabricante ou só por
   parceiro/revenda autorizada (ex.: AutoCAD), ou se é sistema sob medida;
4. procura no edital exigências de **fornecedor autorizado** (revenda autorizada,
   declaração do fabricante, carta de solidariedade…) e mostra o trecho;
5. identifica a **forma de pagamento** pelo órgão: à vista/valor integral, mensal,
   outra periodicidade ou conforme demanda (importa para o preço: licença anual paga
   de uma vez costuma ter desconto em relação à mensal). Aparece junto do prazo e do
   valor estimado;
6. recomenda **disputar**, **avaliar** ou **descartar**.

Os descartados aparecem resumidos no fim do e-mail, para conferência.

As parcerias oficiais da empresa (hoje OpenAI, Anthropic e Google, incluindo Google Cloud) ficam em
[`config/parceiros.txt`](config/parceiros.txt). Quando o edital exige fornecedor
autorizado de um desses fabricantes, o e-mail mostra "somos parceiros" no lugar
do alerta, e a análise não trata a exigência como impedimento. Para incluir uma
nova parceria, acrescente uma linha nesse arquivo e cite-a em
`config/perfil_empresa.txt`.

A identificação do produto e a recomendação usam a IA Claude (Anthropic) e
precisam do segredo **`ANTHROPIC_API_KEY`** (crie em <https://console.anthropic.com>,
em *API Keys*, e cadastre em **Settings → Secrets and variables → Actions**).
Sem ele, a busca funciona como antes e só faz a procura de termos de
"fornecedor autorizado" no texto do edital.

O que a empresa pode ou não fornecer fica descrito em
[`config/perfil_empresa.txt`](config/perfil_empresa.txt), que a IA lê a cada
análise. Ajuste esse texto quando o portfólio mudar. O modelo e o limite diário
de análises ficam em [`config/configuracoes.json`](config/configuracoes.json)
(`modelo_ia`, `max_analises_detalhadas`). O limite (500 por dia) é só uma trava de
segurança contra gasto inesperado: na prática todos os editais do dia são analisados
(costumam ser de 10 a 40).

## Como o filtro funciona

O objeto de cada contratação publicada é comparado com listas de termos (sem
diferenciar maiúsculas/minúsculas, acentos ou pontuação):

| Arquivo | Efeito |
|---|---|
| [`config/termos_principais.txt`](config/termos_principais.txt) | Marcas/plataformas que vocês fornecem e IA generativa → **prioridade ALTA** |
| [`config/termos_gerais.txt`](config/termos_gerais.txt) | Tipos de ferramenta ("inteligência artificial", "videoconferência", "design gráfico"…) → **prioridade MÉDIA** |
| [`config/termos_contexto.txt`](config/termos_contexto.txt) | Palavras de licenciamento ("licença", "assinatura", "subscrição"…): uma delas precisa aparecer junto |
| [`config/termos_exclusao.txt`](config/termos_exclusao.txt) | Descarta falsos positivos (ex.: "lente zoom", cursos e eventos sobre IA) |
| [`config/termos_exclusao_media.txt`](config/termos_exclusao_media.txt) | Descarta da prioridade média sistemas de gestão, desenvolvimento e customização |
| — | Editais centrados em WhatsApp / WhatsApp Business são descartados (exceto se citarem uma plataforma da lista principal) |
| [`config/termos_candidatos.txt`](config/termos_candidatos.txt) | Software/plataforma/licença em geral → enviado à **análise por IA** |

O relatório traz só editais **com prazo de proposta ainda aberto**. Contratações
diretas sem disputa (o órgão já escolheu o fornecedor) aparecem numa seção à
parte, resumida, para acompanhamento de mercado.

Para acrescentar ou remover um termo, basta editar o arquivo pelo próprio site do
GitHub (ícone de lápis), um termo por linha, e salvar (*Commit changes*).

Em [`config/configuracoes.json`](config/configuracoes.json) é possível escolher as
modalidades consultadas (pregão, concorrência, dispensa, inexigibilidade,
credenciamento), quantos dias para trás consultar e se os editais de prioridade
média devem aparecer.

Um edital aparece **uma única vez**: os já informados ficam registrados em
`dados/editais_vistos.json` e não se repetem nos relatórios seguintes.

## Rodar agora (sem esperar o horário)

Aba **Actions → Busca diária de editais → Run workflow**.

- Marque **"Buscar TODOS os editais com proposta ainda aberta"** para um levantamento
  completo do que está aberto hoje no PNCP, com os critérios atuais.
- Ou informe quantos dias para trás consultar (ex.: `7`).

## Rodar no computador (opcional)

```bash
python3 scripts/buscar_editais.py --dias 7 --sem-email
```
