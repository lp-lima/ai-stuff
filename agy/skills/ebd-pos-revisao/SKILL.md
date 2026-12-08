---
name: ebd-pos-revisao
description: >-
  Executa em paralelo os passos pós-revisão de uma aula de EBD (/slides-ebd,
  /teleprompter-ebd e /slides-teleprompter-ebd) via subagentes self (com acesso
  completo aos MCPs ebd-google e canva) após a aula estar pronta na aba Revisada.
  Use quando o usuário pedir /ebd-pos-revisao <curso> - aula <N>.
---

# Pós-Revisão EBD em Paralelo (`/ebd-pos-revisao`)

Orquestra em paralelo a geração de slides regulares no Canva (`/slides-ebd`), o roteiro de
teleprompter (`/teleprompter-ebd`) e os slides verticais para teleprompter (`/slides-teleprompter-ebd`)
para uma aula de EBD já revisada, usando três subagentes `self` via `invoke_subagent` (que herdam
acesso total aos MCPs `ebd-google` e `canva`).

## Fluxo de Execução

1. **Identifique `<curso>` e `<N>`** (e qualquer observação extra) a partir do prompt do usuário.
2. **Dispare três subagentes `self` em paralelo** via `invoke_subagent` com `Model: "inherit"` e `Workspace: "inherit"`:
   - **Subagente 1 (`Role: "Slides EBD"`):**
     Instrua-o a ler e seguir integralmente `/home/lp-lima/.gemini/skills/slides-ebd/SKILL.md`
     para `<curso> - aula <N>`.
     - Se algum tópico ultrapassar 5 itens, ele deve retornar o bloco copiável + lista indexada
       para curadoria e aguardar sua resposta via `send_message` antes de montar o Canva.
   - **Subagente 2 (`Role: "Teleprompter EBD"`):**
     Instrua-o a ler e seguir integralmente `/home/lp-lima/.gemini/skills/teleprompter-ebd/SKILL.md`
     para `<curso> - aula <N>`.
   - **Subagente 3 (`Role: "Slides Teleprompter EBD"`):**
     Instrua-o a ler e seguir integralmente `/home/lp-lima/.gemini/skills/slides-teleprompter-ebd/SKILL.md`
     para `<curso> - aula <N>` (monta no Canva `1080×1920`, exporta PNGs em `.zip` único em
     `Downloads` e faz upload automático em `Slides/Teleprompter` no Google Drive).
3. **Gerencie retornos e curadoria:**
   - Se o subagente de Slides regulares pedir curadoria de tópicos com > 5 itens, repasse imediatamente o
     bloco copiável e a lista indexada ao usuário (informando também o status dos outros dois subagentes).
     Quando o usuário responder, encaminhe a escolha ao subagente de Slides via `send_message`.
   - Se o usuário posteriormente pedir `"baixe os slides"` / `"baixe a aula"`, encaminhe ao
     subagente de Slides regulares via `send_message`.
4. **Resumo final único e direto** quando todos concluírem:
   - **Slides regulares (Canva):** aba fonte + título + `edit_url` (lembrando o gatilho `"baixe os slides"`).
   - **Teleprompter (Google Docs):** modo executado + links diretos das abas `✅ Revisada` e
     `✍🏽 Original` + estatísticas de palavras/redução.
   - **Slides para teleprompter (Canva + Downloads + Drive):** título + `edit_url` no Canva +
     caminho local do `.zip` em `Downloads` + link do `.zip` e da pasta `Slides/Teleprompter` no Drive (MD5 validado).
