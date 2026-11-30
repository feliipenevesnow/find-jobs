## Consulta antes de editar código

Antes da primeira edição de código em cada tarefa, consulte `codegraph_explore` no índice deste projeto para localizar os símbolos envolvidos e verificar seus chamadores e dependências. Leia os trechos relevantes antes de editar. Se o MCP estiver indisponível, consulte o mesmo índice com `codegraph.cmd explore` na raiz do projeto.

<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->
