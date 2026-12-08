# Referência Compartilhada — Slides EBD no Canva & Google Drive

Esta referência centraliza a infraestrutura, convenções de pastas/nomes, segurança de transações no Canva MCP e higiene de ferramentas compartilhadas entre os skills **`slides-ebd`** (slides regulares 1920×1080 em PDF) e **`slides-teleprompter-ebd`** (slides verticais 1080×1920 em ZIP de PNGs).

---

## 1. Descoberta e Registro da Pasta do Curso no Canva

A hierarquia padrão no Canva é:
`EBD > [YYYY] > [N° bimestre] > [Nome do Curso]`
*(Exemplo: `EBD > 2026 > 4° bimestre > Profetas menores`)*

1. **Atalho preferencial:** use `canva_folder_id` retornado por `ebd-google` → `read_lesson` (ou `list_courses`).
2. **Descoberta pela hierarquia (quando `canva_folder_id` estiver ausente/`null`):**
   - Liste a pasta raiz `EBD` (`folder_id: "FAFnUWTeh5Q"`, ou localize via `search-folders` com `query: "EBD"`).
   - Navegue por `[YYYY]` → `[N° bimestre]` → `[Nome do Curso]` com `list-folder-items(item_types=["folder"])`.
   - **NUNCA** use nem copie designs de pastas chamadas `Pastas de template (não usar)` ou similares.
   - Assim que localizar a pasta do curso, atualize `"canva_folder_id"` e `"canva_folder_path"` em `/mnt/c/Users/lplim/repos/revisao_ebd/cursos_registrados.json` (via `edit_file`).

---

## 2. Espelhamento de Organização e Nomenclatura (Canva ↔ Downloads ↔ Drive)

| Tipo de slide | Proporção | Pasta no Canva | Prefixo e nome do design/arquivo | Formato exportado | Destino no Google Drive |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Regular** (`slides-ebd`) | `1920×1080` (16:9) | `<Pasta do Curso>` | `(Slides) Aula XX - <Curso>` | PDF único (`.pdf`) | `<Curso>/Slides/` |
| **Teleprompter** (`slides-teleprompter-ebd`) | `1080×1920` (9:16) | `<Pasta do Curso>/Slides para teleprompter` | `(Slides - Telep) Aula XX - <Curso>` | ZIP único com `1.png`..`N.png` (`.zip`) | `<Curso>/Slides/Teleprompter/` |

**Regras de nomenclatura:**
- Sempre use dois dígitos para o número da aula (`01`, `02`, ..., `08`).
- **Herde a capitalização exata de `<Curso>`** dos slides regulares já existentes na pasta do curso no Canva (ex.: se os regulares são `(Slides) Aula 06 - Profetas menores`, o de teleprompter deve ser `(Slides - Telep) Aula 06 - Profetas menores`).
- Em `/mnt/c/Users/lplim/Downloads`, salve **apenas** o arquivo final (`.pdf` nos regulares; `.zip` nos de teleprompter, nunca imagens soltas).

---

## 3. Segurança e Boas Práticas no Canva MCP

1. **Nunca edite um design-fonte original:**
   - Leia o design-fonte **sem** `open_transaction` (`read-design` somente leitura).
   - Crie sempre um novo design via `copy-design` (quando a contagem de páginas é idêntica) ou `merge-designs` (`type: "create_new_design"`, quando a quantidade de tópicos varia), movendo imediatamente o novo design para a pasta de destino com `move-item-to-folder`.
2. **Proteção contra sobrescrita:**
   - Se já existir na pasta de destino um design com o título exato da aula alvo `XX`, **não** sobrescreva nem exclua o existente; crie uma nova cópia a partir da aula anterior de maior índice (salvo se o usuário pedir explicitamente para editar um `design_id` específico).
3. **Ciclo de transação única e limpa:**
   - Abra **uma única transação** na nova cópia (`read-design(..., open_transaction=true)`).
   - Agrupe todas as operações de cada página em **1 chamada `edit-design`** com `finalize: "keep_open"`.
   - Ao concluir, salve com `edit-design(transaction_id=..., finalize="commit")` (sem `operations`).
   - Em caso de aborto ou erro irrecuperável, feche sempre com `finalize: "cancel"` — **nunca deixe transações abertas**.
4. **Restrições técnicas conhecidas do Canva MCP:**
   - **`resize_element` em texto:** informe **apenas `width`** (nunca `height`, que é calculada automaticamente).
   - **Preservação de fonte e estilos inline:** `format_text` não altera a família da fonte (`fontRef`); portanto, **sempre reaproveite caixas de texto herdadas do modelo** com `replace_text` ou `find_and_replace_text` em vez de recriá-las com `add_text`. Para preservar estilos mistos (`fontWeight`, cores diferentes por `textRegion`, marcadores de lista), use `find_and_replace_text`.
   - **Páginas `type: "unsupported"`:** designs de tipo `unknown` (ex.: `CAPAS 4°BIM/2026`) podem retornar `type: "unsupported"` no `read-design` e não aceitam edição por elemento. Sempre derive novos designs a partir de páginas `type: "fixed"` (de `presentation` ou `custom`).

---

## 4. Paleta de Fundo por Curso (Capas em `Downloads` / Canva)

Usada apenas no **bootstrap da 1ª aula de teleprompter** de um curso novo (a partir da 2ª aula, o fundo é herdado automaticamente ao copiar a aula anterior da subpasta `Slides para teleprompter`):

| Curso | Cor de fundo (sobre textura halftone, `opacity: 0.90`) | Cor do texto | Capa de referência em `Downloads` |
| :--- | :--- | :--- | :--- |
| `profetas menores` | `#3c1f47` | `#e7d9cd` | `Capa - Profetas Menores.jpeg` |
| `filipenses` | `#3c1f47` | `#e7d9cd` | `Capa - Filipenses.jpeg` |

*(Para novos cursos, leia a imagem de capa do curso em `/mnt/c/Users/lplim/Downloads/Capa - <Curso>.*` via `read_file` para escolher o tom escuro dominante equivalente que garanta alto contraste com `#e7d9cd`, e registre o hex nesta tabela.)*

---

## 5. Política Estrita de Ferramentas (Zero Terminal / Zero `.md` / Zero Prompts)

- **PROIBIÇÃO TOTAL de `run_command`, Git e arquivos `.md` intermediários** em ambos os skills (inclusive durante download/compactação/upload — delegue tudo ao MCP `ebd-google`).
- **Ferramentas permitidas:**
  - `ebd-google` MCP: `list_courses`, `read_lesson`, `read_guidelines`, `save_slides_pdf`, `save_teleprompter_slides_zip`.
  - `canva` MCP: `list-folder-items`, `search-folders`, `create-folder`, `read-design`, `copy-design`, `merge-designs`, `resize-design`, `move-item-to-folder`, `edit-design`, `get-export-formats`, `export-design`.
  - `read_file` (apenas para esta referência, schemas MCP em `/home/lp-lima/.gemini/antigravity-cli/mcp/`, thumbnails retornadas pelo Canva e imagem de capa em `Downloads` no bootstrap).
  - `edit_file` (apenas para registrar `canva_folder_id` em `cursos_registrados.json` quando ausente, ou atualizar a tabela de paleta acima).
