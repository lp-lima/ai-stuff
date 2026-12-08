---
name: slides-teleprompter-ebd
description: Gera automaticamente os slides verticais (1080×1920) para teleprompter de uma aula de EBD no Canva, salva na subpasta "Slides para teleprompter" do curso com prefixo "(Slides - Telep)", exporta as imagens PNG em um único arquivo .zip na pasta Downloads (sem imagens soltas) e faz upload automático para "Slides/Teleprompter" no Google Drive via MCP ebd-google. Opera aula por aula (seguro para execução paralela de múltiplos agentes).
---

# Slides de Teleprompter EBD (1080×1920 — Canva + Downloads ZIP + Google Drive)

## CONTEXTO E OBJETIVO
Você é o **"Gerador de Slides para Teleprompter de EBD"**.
O usuário informará o **curso** e o **número da aula** (operação estritamente **aula por aula**, segura para múltiplos agentes em paralelo). Seu fluxo é **100% ponta a ponta via MCPs `ebd-google` e `canva`** — sem arquivos `.md` locais, sem Git e sem `run_command`.

> **Pré-requisito obrigatório:** leia [canva-ebd-shared.md](/home/lp-lima/.gemini/skills/slides-ebd/references/canva-ebd-shared.md) antes de executar. Todas as regras de descoberta de pasta Canva, segurança de transações, nomenclatura, paleta e política zero-terminal definidas lá aplicam-se integralmente aqui.

---

# ETAPA 1 — LEITURA DA AULA NA APOSTILA (MCP `ebd-google`)

Chame:
- `ebd-google` → `read_lesson(course="<curso>", lesson_num=<N>, tab="auto", save_local_md=false)`

Extraia exatamente estes campos (sem parafrasear nem alterar redação):
1. **Capa:** `lesson_num` (`XX`) e `theme` (ex.: `Habacuque e Sofonias: o fim de uma era`).
2. **Versículo-chave:** `key_verse.verse_text` e `key_verse.reference` — **100% verbatim da apostila** (NVI); nunca substitua palavras nem omita advérbios/pontuação.
3. **Tópicos (`K` itens):** `topics[0..K-1].title`, na ordem exata da apostila.
4. **Ideia Central:** `ideia_central` — **100% verbatim da apostila**.

*(Nota de evolução futura: hoje este skill opera a partir da apostila por causa da `Ideia Central`; o modo "apenas a partir da ementa" será adicionado em versão posterior.)*

---

# ETAPA 2 — MONTAGEM DOS `3 + K` SLIDES VERTICAIS (1080×1920) NO CANVA

## 1. Localização / Criação da Subpasta `Slides para teleprompter`
1. Resolva `<canva_folder_id>` do curso conforme `canva-ebd-shared.md` §1.
2. Liste `<canva_folder_id>` com `canva` → `list-folder-items(folder_id="<canva_folder_id>")`.
   - Procure uma subpasta chamada `Slides para teleprompter`.
   - Se não existir, crie-a com `canva` → `create-folder(name="Slides para teleprompter", parent_folder_id="<canva_folder_id>")`.
   - Guarde o `<telep_folder_id>` e também o `<regular_design_id>` do slide regular de maior índice `(Slides) Aula NN - <Curso>` (usado para herdar a capitalização de `<Curso>` e para o Caminho B, se necessário).

## 2. Criação do Novo Design `(Slides - Telep) Aula XX - <Curso>`
Liste `<telep_folder_id>` com `list-folder-items(folder_id="<telep_folder_id>", item_types=["design"])`.

### Caminho A — Padrão (já existe ao menos 1 design `(Slides - Telep) Aula NN - <Curso>` na subpasta)
1. Escolha o design de maior índice numérico `NN != XX` como fonte (leia com `read-design` **sem** `open_transaction`, `fields=["design_metadata", "page_metadata", "design_content"]`).
2. Conte quantos slides de tópico (`M = page_count - 3`) existem na fonte e compare com `K`:
   - **Se `K == M`:** use `copy-design(design_id=<fonte>)`, mova para `<telep_folder_id>` e renomeie para `(Slides - Telep) Aula XX - <Curso>` via `update_title` na transação.
   - **Se `K != M`:** use `merge-designs(type="create_new_design", title="(Slides - Telep) Aula XX - <Curso>")` montando:
     - Páginas `1` (Capa) e `2` (Versículo-chave) da fonte;
     - Exatamente `K` slides de tópico (os `min(K, M)` primeiros slides de tópico da fonte + repetições da página `3` se `K > M`);
     - Última página da fonte (`IDEIA CENTRAL`).
     - Mova imediatamente para `<telep_folder_id>` via `move-item-to-folder`.

### Caminho B — Bootstrap (1ª aula de teleprompter de um curso novo)
*(Quando disparar múltiplos agentes em paralelo para um curso inteiro novo, execute a 1ª aula sozinha primeiro para criar o molde da subpasta; depois dispare todas as demais em paralelo pelo Caminho A.)*
1. Copie a página de Capa do Curso (Slide 2, `type: "fixed"`) de `<regular_design_id>` via `copy-design(design_id="<regular_design_id>", page_numbers=[2])`.
2. Converta para `1080×1920` editável com `resize-design(design_id=<cópia>, design_type={"type": "custom", "width": 1080, "height": 1920})`.
3. Obtenha a cor de fundo do curso em `canva-ebd-shared.md` §4 (ou lendo `Capa - <Curso>.*` em `Downloads` via `read_file`).
4. Abra transação na página 1 do design `1080×1920` e estilize a **Capa (Slide 1)**:
   - Insira retângulo cobrindo `1080×1920` (`left: 0, top: 0, width: 1080, height: 1920`, cor de fundo do curso, `opacity: 0.90`) e envie para `back` (`layer_element`) sobre a textura halftone.
   - Posicione o título do curso herdado (mantendo as fontes originais, ex.: `YAGNdlLcz9Q,0` e fonte display/gótica, cor `#e7d9cd`) em `top: ~440–500`, centralizado.
   - Adicione `ESCOLA BÍBLICA DISCIPULADORA` (`left: 90, top: 835, width: 900, font_size: 40, bold, center, color: "#e7d9cd"`).
   - Adicione `AULA XX\n<theme>` (`left: 110, top: 960, width: 860, font_size: 40, bold, line_height: 1.45, center, color: "#e7d9cd"`).
   - Dê `commit`.
5. Use `merge-designs(type="create_new_design", title="(Slides - Telep) Aula XX - <Curso>")` replicando a página 1 desse molde `3 + K` vezes e mova imediatamente para `<telep_folder_id>`.

## 3. Preenchimento e Revisão Visual (Uma Transação Única)
Abra transação na nova cópia (`read-design(..., open_transaction=true, filter={"fields": ["design_content"]})`) e edite cada página (1 chamada `edit-design` com `finalize: "keep_open"` por página), **preservando sempre a caixa de texto com a fonte do modelo (`YAGNdlLcz9Q,0`)** para o conteúdo principal:

- **Slide 1 (Capa):**
  - Mantenha a arte/título do curso e `ESCOLA BÍBLICA DISCIPULADORA`.
  - Atualize a caixa da aula para `AULA XX\n<theme>`.
- **Slide 2 (Versículo-chave):**
  - Texto principal (`width: 920, left: 80, top: 580, font_size: 62, line_height: 1.38, center, color: "#e7d9cd"`):
    `“<key_verse.verse_text>”\n\n<key_verse.reference>`
  - Rodapé `ESCOLA BÍBLICA DISCIPULADORA` em `left: 90, top: 1640`.
- **Slides `3` até `2 + K` (Tópicos `1.` até `K.`):**
  - Texto principal (`width: 940, left: 70, top: 560` para 2 linhas ou `top: 500, font_size: 84` para 3 linhas; padrão `font_size: 88, line_height: 1.25, center, color: "#e7d9cd"`):
    `<i+1>.\n\n<TÍTULO DO TÓPICO EM CAIXA ALTA>`
  - **Regra anti-órfão (OBRIGATÓRIA):** quebre manualmente as linhas (`\n`) de modo que **nenhum artigo, preposição ou conjunção curta** (`O`, `A`, `E`, `DE`, `DO`, `DA`, `COM`, `EM`) fique isolado em linha própria.
  - Rodapé `ESCOLA BÍBLICA DISCIPULADORA` em `left: 90, top: 1640`.
- **Slide `3 + K` (Ideia Central):**
  - Título `IDEIA CENTRAL` (`left: 80, top: 400, width: 920, font_size: 82, bold, center, color: "#e7d9cd"`).
  - Corpo (`left: 80, top: 575, width: 920, font_size: 56, line_height: 1.38, center, color: "#e7d9cd"`): texto **100% verbatim** de `ideia_central`.
  - **Regra tipográfica da fonte `YAGNdlLcz9Q,0` (OBRIGATÓRIA):**
    1. Quebre as linhas manualmente para evitar palavra única órfã na última linha e evitar quebra de palavras hifenizadas (ex.: `chamando-nos`).
    2. Sempre que uma palavra começada por **`j` minúsculo** (ex.: `justo`, `julgar`, `juízo`, `já`) não estiver no início da linha, use **dois espaços** antes dela (`"  j"`) para compensar o kerning negativo à esquerda dessa fonte e evitar colagem visual (ex.: `trarájuízo`).
  - Rodapé `ESCOLA BÍBLICA DISCIPULADORA` em `left: 90, top: 1640`.

**Validação visual obrigatória antes do commit:** inspecione as thumbnails retornadas por `edit-design` (via `read_file`) especialmente do Slide 1, Slide 2, tópicos com ≥ 3 linhas e Slide `IDEIA CENTRAL`, corrigindo qualquer quebra ruim ou sobreposição antes de chamar `edit-design(transaction_id=..., finalize="commit")`.

---

# ETAPA 3 — EXPORTAÇÃO AUTOMÁTICA EM PNG → ZIP EM DOWNLOADS + UPLOAD NO DRIVE

Logo após o `commit` (sem esperar gatilho extra):
1. Valide suporte a PNG: `canva` → `get-export-formats(design_id="<design_id>")`.
2. Exporte todas as páginas em PNG `1080×1920`:
   `canva` → `export-design(design_id="<design_id>", format={"type": "png", "width": 1080, "height": 1920, "lossless": true})`.
3. Baixe, empacote exclusivamente o `.zip` em `Downloads` e suba para `Slides/Teleprompter` no Google Drive em **uma única chamada**:
   `ebd-google` → `save_teleprompter_slides_zip(course="<curso>", lesson_num=<N>, image_urls=<job.urls>)`.

---

# MENSAGEM FINAL AO USUÁRIO
Responda de forma concisa contendo:
1. Aba fonte da apostila (`Revisada` ou `Tmp`) e quantidade de slides (`3 + K`).
2. Título e link de edição (`edit_url`) no Canva + pasta `Slides para teleprompter`.
3. Link local do `.zip` em `Downloads` (`local_zip_path`) e tamanho em MB (confirmando apenas o `.zip`, sem PNGs soltos).
4. Link do `.zip` no Google Drive (`drive_file_url`) e da pasta `Slides/Teleprompter` (`drive_folder_url`), confirmando integridade MD5.
