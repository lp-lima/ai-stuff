---
name: fechamento-bimestre-ebd
description: >-
  Executa automaticamente o fechamento completo de um ou mais cursos de EBD ao
  final de um bimestre: adapta capas para proporção A4 (quando necessário),
  insere cada capa em página cheia na 1ª página da aba 'Revisada' da apostila
  no Google Docs, exporta Ementa e Diretrizes em PDFs separados para Downloads e
  Drive ('Ementa(s) e diretrizes'), e exporta a apostila completa em PDF para
  Downloads e Drive ('Aulas em PDF') via MCP ebd-google, sem terminal nem etapas
  manuais. Use quando o usuário pedir /fechamento-bimestre-ebd ou solicitar o
  fechamento/finalização de cursos ou do bimestre da EBD.
---

# Fechamento de Bimestre EBD (`/fechamento-bimestre-ebd`)

Automatiza de ponta a ponta a finalização das apostilas e documentos de apoio de um ou mais cursos da EBD ao final de um bimestre, seguindo **estritamente** o padrão visual e estrutural do modelo (`Apostila - Profetas maiores`): capa em página cheia A4 na Página 1 da aba `Revisada` (sem página em branco intermediária), PDFs separados de Ementa e Diretrizes na pasta `Ementa(s) e diretrizes` e PDF completo da apostila na pasta `Aulas em PDF`.

## Regras Invioláveis

- **Zero trabalho manual e zero terminal:** toda leitura/edição no Google Docs e todo upload no Google Drive devem ser feitos exclusivamente via MCP `ebd-google` (`list_courses`, `insert_cover_image`, `export_guidelines_pdfs`, `export_full_apostila_pdf`).
- **Padrão único do modelo (sem perguntas de estilo/proporção):** TODO o formato (A4 retrato página cheia, margens `0 pt` na Seção 1, `Introdução ao curso` começando na Página 2) segue o modelo `Apostila - Profetas maiores`. As imagens de capa fornecidas pelo usuário servem apenas como referência de arte, cor e conteúdo — **nunca** pergunte ao usuário se deseja alterar proporção, bordas ou layout.
- **Paralelismo:** sempre execute cursos independentes em paralelo (tanto na adaptação de capas quanto nas chamadas MCP).

## Fluxo de Execução

### 1. Identificar cursos e capas
1. Chame `ebd-google` → `list_courses` para obter a lista de cursos registrados e confirmar as chaves exatas dos cursos solicitados (ex.: os cursos do bimestre indicado pelo usuário).
2. Localize as imagens de capa correspondentes em `/mnt/c/Users/lplim/Downloads` (ou no caminho informado pelo usuário), tipicamente nomeadas `Capa - <Curso>.jpeg` / `.jpg` / `.png`.
3. Inspecione cada imagem de capa com `read_file` para verificar se ela já está na proporção A4 retrato (`~1 : 1.414`, tolerância ±5%) ou em outra proporção (por exemplo, `9:16` / Stories).

### 2. Adaptar capas fora do padrão A4 (em paralelo)
- Se a capa já estiver em proporção A4 retrato (`~0.68–0.74` largura/altura) com logo e título bem afastados das bordas, use o arquivo diretamente.
- Se a capa estiver em outra proporção (ex.: `9:16` vertical), dispare **em paralelo** um subagente `image-generator` por curso para recompô-la em formato retrato **`2:3`** (preferencial, pois é ligeiramente mais alto que A4 `1:√2` e o recorte ancorado no topo `top=0` em `insert_cover_image` preserva **100% das margens esquerda, direita e superior**, protegendo o logotipo da igreja no canto superior direito!):
  - **Brief obrigatório:**
    1. Preservar 100% da arte, paleta de cores, tipografia, título, subtítulo, ilustrações e logotipo da igreja originais da capa de referência; nunca inventar textos nem adicionar molduras/bordas brancas.
    2. **Margem de segurança (bleed) de 10–12%:** manter o logotipo da igreja (canto superior direito) e todos os textos/elementos-chave com pelo menos **10% a 12% de folga** em relação às bordas direita e superior, preenchendo a faixa externa apenas com continuação contínua do fundo/gradiente/textura (**sem linhas de emenda visíveis**).
  - Conferir visualmente cada imagem gerada com `read_file` **antes** de inserir; se houver emenda visível ou logotipo muito próximo da borda, rejeitar e regerar.

### 3. Inserir capas e exportar Ementas/Diretrizes (em paralelo)
Para cada curso, dispare em paralelo via MCP `ebd-google`:
1. **`insert_cover_image`:**
   - `course`: chave do curso
   - `image_path`: caminho da capa A4 (original ou adaptada)
   - `tab`: `"Revisada"`
   - `crop_to_page_aspect`: `true`
   - Verifique no retorno que `first_heading_page == 2`. (Caso retorne `> 2`, investigue cabeçalhos/rodapés vazios ou quebras extras na aba `Revisada` antes de prosseguir.)
2. **`export_guidelines_pdfs`:**
   - `course`: chave do curso
   - Gera automaticamente `Ementa - <Curso>.pdf` e `Diretrizes - <Curso>.pdf` em `/mnt/c/Users/lplim/Downloads` e faz upload/atualização in-place na pasta `Ementa(s) e diretrizes` do curso no Drive com validação MD5.

### 4. Exportar apostilas completas (em paralelo)
Assim que `insert_cover_image` concluir com `first_heading_page == 2` para cada curso, dispare em paralelo via MCP `ebd-google`:
- **`export_full_apostila_pdf`:**
  - `course`: chave do curso
  - `tab`: `"Revisada"`
  - Aplica automaticamente sangria total na Página 1 (`-1, -1, W+2, H+2`, igual ao modelo `Apostila - Profetas maiores`), eliminando a faixa branca residual de `~1.5 pt` que o Google Docs insere em imagens inline no topo/esquerda.
  - Salva `Apostila - <Curso>.pdf` em `/mnt/c/Users/lplim/Downloads` e faz upload/atualização in-place na pasta `Aulas em PDF` do curso no Drive com validação MD5.
  - Verifique `orphan_headings_detected` no retorno. Se houver algum título órfão detectado, informe claramente ao usuário (ou corrija `keepWithNext` na aba `Revisada` e re-exporte).

### 5. Validação visual final
1. Use `read_file` nas páginas `1` a `3` de cada `Apostila - <Curso>.pdf` em `/mnt/c/Users/lplim/Downloads` para confirmar visualmente:
   - Página 1 = capa A4 em **sangria total** (0 faixa branca em qualquer uma das 4 bordas — topo, base, esquerda e direita);
   - **Logotipo da igreja 100% íntegro** e afastado das bordas, sem cortes de texto nem linhas de emenda no fundo;
   - Página 2 = início imediato do conteúdo (`Introdução ao curso` ou `Aula 01`), sem página em branco intermediária;
   - Margens normais preservadas a partir da Página 2.
2. Opcionalmente, confira a 1ª página dos PDFs de Ementa e Diretrizes se houver qualquer dúvida na exportação.
3. **Higiene do Drive:** `insert_cover_image` revoga `anyoneWithLink` e move automaticamente o arquivo temporário `_tmp_cover_ebd_*.jpg` para a lixeira via Apps Script (`action: "trash_file"`), não deixando restos nas pastas dos cursos.

### 6. Relatório final
Apresente um resumo conciso em PT-BR por curso contendo:
- Link clicável (`file:///mnt/c/...`) para todos os PDFs salvos em `Downloads`;
- Links do Google Docs (aba `Revisada` atualizada) e do Google Drive para os 3 PDFs enviados (`Ementa`, `Diretrizes`, `Apostila`), com contagem de páginas e status de validação (`first_heading_page: 2`, `orphan_headings_detected: []`, MD5 validado).
