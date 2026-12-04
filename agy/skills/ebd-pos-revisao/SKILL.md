---
name: ebd-pos-revisao
description: >-
  Executa em paralelo os passos pós-revisão de uma aula de EBD (/frases-para-slides-ebd e
  /teleprompter-ebd) usando subagentes no modelo Flash após a aula estar pronta na aba
  Revisada (ou Tmp). Use quando o usuário pedir /ebd-pos-revisao <curso> - aula <N>.
---

# Pós-Revisão EBD em Paralelo (`/ebd-pos-revisao`)

Orquestra em paralelo a geração de slides no Canva e o roteiro de teleprompter para uma
aula de EBD já revisada, economizando tempo e cota ao delegar ambos para subagentes `flash`.

## Fluxo de Execução

1. **Identifique `<curso>` e `<N>`** a partir do prompt do usuário.
2. **Dispare dois subagentes `self` em paralelo** com `Model: "flash"` via `invoke_subagent`:
   - **Subagente 1 (`Role: "Slides EBD (Flash)"`)**:
     Instrua-o a ler e seguir integralmente `/home/lp-lima/.gemini/skills/frases-para-slides-ebd/SKILL.md`
     para `<curso> - aula <N>`.
     - Se algum tópico ultrapassar 5 frases, ele deve retornar a lista numerada para curadoria
       e aguardar sua resposta antes de montar o Canva.
   - **Subagente 2 (`Role: "Teleprompter EBD (Flash)"`)**:
     Instrua-o a ler e seguir integralmente `/home/lp-lima/.gemini/skills/teleprompter-ebd/SKILL.md`
     para `<curso> - aula <N>`.
3. **Aguarde ambos concluírem** (ou repasse ao usuário se o Subagente 1 pedir curadoria de >5 frases).
4. **Apresente um resumo único e direto** com:
   - Link de edição do Canva (`edit_url`) + aba fonte utilizada;
   - Caminho absoluto do checkpoint `.md` do teleprompter + link do Google Doc de teleprompter.
