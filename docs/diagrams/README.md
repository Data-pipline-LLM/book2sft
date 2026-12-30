# Book2SFT architecture diagrams

These diagrams are based on the repository's current source and Compose configuration. They describe intended connections, not a verified running server. The legacy deployment is an alternative path and shares processing code with the operations worker through `PipelineAdapter`.

| View | PlantUML source | SVG | PNG |
| --- | --- | --- | --- |
| C4 level 1: system context | [source](01-system-context.puml) | [SVG](Book2SFT_System_Context.svg) | [PNG](Book2SFT_System_Context.png) |
| C4 level 2: containers | [source](book2sft-container.puml) | [SVG](Book2SFT_Container.svg) | [PNG](Book2SFT_Container.png) |
| C4 level 3: operations components | [source](03-operations-components.puml) | [SVG](Book2SFT_Operations_Components.svg) | [PNG](Book2SFT_Operations_Components.png) |
| C4 level 4-style code map | [source](07-code-map.puml) | [SVG](Book2SFT_Code_Map.svg) | [PNG](Book2SFT_Code_Map.png) |
| Deployment view | [source](04-deployment.puml) | [SVG](Book2SFT_Deployment.svg) | [PNG](Book2SFT_Deployment.png) |
| Dynamic view: PDF upload to download | [source](05-upload-sequence.puml) | [SVG](Book2SFT_Upload_to_Output.svg) | [PNG](Book2SFT_Upload_to_Output.png) |
| Legacy flow | [source](06-legacy-flow.puml) | [SVG](Book2SFT_Legacy_Flow.svg) | [PNG](Book2SFT_Legacy_Flow.png) |

Render locally with `JAVA_TOOL_OPTIONS=-Djava.awt.headless=true plantuml -tsvg -tpng docs/diagrams/*.puml`.

Scope: `compose.task2.yml`, `docker-compose.yml`, `backend/main.py`, and `backend/ops/`. The internal design of the sibling Chunker and SFT repositories, the external OCR/model services, and the actual production deployment were not inspected here.
