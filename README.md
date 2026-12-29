# AI Software Factory — Orca POC

> **Propósito:** convertir una issue (de Jira o GitHub Issues) y su especificación SDD en un Merge Request de GitLab o Pull Request de GitHub, implementado, probado y revisado por agentes de IA, con intervención humana cuando sea necesaria y notificación final en Microsoft Teams o Google Chat.

Este documento explica el problema que resuelve el proyecto, la arquitectura, el flujo funcional, las decisiones de diseño, las responsabilidades de los agentes, la configuración actual y el camino previsto para evolucionar el POC hacia una solución más completa.

---

## 1. Resumen ejecutivo

La AI Software Factory automatiza de forma controlada el ciclo que va desde una petición de cambio de software hasta una propuesta de código lista para revisión humana.

La entrada es una issue de **Jira o GitHub Issues** que debe enlazar con una especificación **SDD (Software Design Description)** en Markdown. La fábrica comprueba primero que la petición esté suficientemente definida; después analiza si el cambio es viable en el repositorio existente, prepara un plan técnico, solicita aprobación humana, implementa el cambio en un entorno aislado, ejecuta pruebas y somete el resultado a una revisión independiente. Si todas las puertas de calidad se superan, prepara un Merge Request/Pull Request en GitLab o GitHub y avisa por Microsoft Teams o Google Chat.

La solución se construye inicialmente sobre **Orca IDE como motor de orquestación** y **OpenCode como CLI de agentes**. Esta elección permite obtener un POC rápido aprovechando capacidades existentes de Orca: Runs, Tasks, workers supervisados, dependencias, worktrees, mensajería y decision gates.

**Orca no debe convertirse en una dependencia del núcleo funcional.** La definición del proceso, las instrucciones de los agentes, los contratos, el SDD, las políticas y los criterios de calidad se mantienen independientes del runtime. La integración específica de Orca vive en `adapters/orca/`. En el futuro se podrá sustituir Orca por otro motor sin tener que rediseñar la fábrica completa.

La fábrica está implementada de extremo a extremo: `factory-start` crea el Run, congela los snapshots de issue y SDD y lanza el coordinador, que ejecuta y reanuda todas las fases (validación, viabilidad, planificación con aprobación humana, implementación en worktree dedicado, testing determinista, revisión independiente, publicación de MR/PR con aprobación humana y notificación). El flujo completo está cubierto por pruebas de integración con Orca simulado, git real y endpoints HTTP simulados; antes de usarla contra servicios reales hay que validar credenciales, permisos y comportamiento de los proveedores en el entorno objetivo (ver limitaciones actuales).

La configuración es **global para toda la fábrica**: la fábrica tiene sus propias credenciales para todos los recursos y no existe configuración por proyecto. Al ejecutar se pasa la carpeta de trabajo del repositorio objetivo y el ID de la issue; el `origin` del repositorio determina el SCM y el ID de la issue determina el tracker global que se usa.

## 2. Objetivos

### 2.1 Objetivo principal

A partir de una issue (Jira o GitHub Issues) bien definida y su SDD:

1. Validar que la petición es correcta, completa, coherente y verificable.
2. Evaluar la viabilidad del cambio sobre el código existente.
3. Diseñar un plan técnico y resolver las dudas con el developer.
4. Implementar el cambio usando agentes, skills, subagentes y worktrees cuando aporten valor.
5. Ejecutar las pruebas relevantes.
6. Revisar de forma independiente la arquitectura, la calidad y el cumplimiento de la petición original.
7. Crear un Merge Request/Pull Request claro y trazable en GitLab o GitHub.
8. Notificar en el canal configurado (Microsoft Teams o Google Chat) que el MR/PR está listo para revisión.

### 2.2 Objetivos de diseño

- **Human-in-the-loop:** el developer puede responder preguntas, aclarar requisitos y aprobar planes o acciones sensibles. El flujo debe continuar desde el punto en que quedó suspendido.
- **Calidad antes que velocidad:** ningún resultado de un agente se acepta únicamente porque el agente haya declarado que ha terminado.
- **Trazabilidad:** cada decisión y cada artefacto deben poder relacionarse con la issue, la versión del SDD y el plan aprobado.
- **Reanudación:** una ejecución debe poder recuperarse después de una interrupción sin repetir operaciones ni perder el contexto.
- **Límites operativos:** configurar reintentos y timeouts por fase, además de límites globales y de ciclos de revisión.
- **Aislamiento:** implementar en worktrees separados y aplicar permisos mínimos.
- **Coste controlado:** empezar con modelos gratuitos disponibles en OpenCode y poder cambiar los modelos desde configuración.
- **Portabilidad:** evitar que prompts, agentes, contratos y lógica funcional dependan de Orca.

### 2.3 Fuera del alcance inicial

El primer POC no pretende:
- desplegar automáticamente a producción;
- aprobar o fusionar MRs sin intervención humana;
- reemplazar el proceso de priorización de producto;
- aceptar requisitos ambiguos y decidir silenciosamente qué quiso decir el solicitante;
- garantizar que un modelo gratuito mantenga siempre disponibilidad, cuota o calidad;
- ofrecer desde el primer día un motor de workflows propio;
- soportar cualquier proveedor, repositorio o configuración Jira/GitLab sin adaptación.

## 3. Flujo funcional de extremo a extremo

```mermaid
flowchart TD
    A["Issue (Jira/GitHub) + SDD Markdown"] --> B["1. Validación de especificación"]
    B -->|PASS| C["2. Análisis de viabilidad"]
    B -->|QUESTIONS| H["Esperar respuesta humana"]
    B -->|FAIL| X["Bloqueado / rechazado"]
    H --> B
    C -->|PASS| D["3. Plan técnico"]
    C -->|QUESTIONS| H
    C -->|BLOCKED| X
    D -->|READY| E["Aprobación humana del plan"]
    D -->|QUESTIONS| H
    E --> F["4. Implementación en worktree"]
    F --> G["5. Tests"]
    G -->|PASS| I["6. Revisión independiente"]
    G -->|FAIL| F
    I -->|CHANGES_REQUESTED| F
    I -->|APPROVED| J["7. Aprobación y creación de MR/PR"]
    J --> K["8. Notificación (Teams/Google Chat)"]
    K --> L["COMPLETED"]
```

### Fase 1 — Validación de la issue y del SDD

Al crear el Run, la fábrica obtiene la issue del tracker global configurado (Jira o GitHub Issues) y guarda un snapshot inmutable junto con el SDD. El validador comprueba que la petición contiene información suficiente para que un equipo de ingeniería pueda implementarla sin tener que inventar requisitos.

Comprueba, cuando aplique:
- problema, objetivo y comportamiento actual/esperado;
- alcance y exclusiones;
- requisitos funcionales identificados;
- criterios de aceptación comprobables;
- requisitos no funcionales;
- cambios de datos, APIs, eventos y compatibilidad;
- restricciones, dependencias y tratamiento de errores;
- necesidades de pruebas;
- contradicciones, supuestos y preguntas abiertas.

Resultados posibles:

- `PASS`: la definición permite continuar.
- `QUESTIONS`: hay dudas que debe resolver una persona. La ejecución se suspende.
- `FAIL`: hay contradicciones o carencias fundamentales. No se implementa.

No todas las secciones del SDD son obligatorias para todos los cambios. Se puede marcar una sección como `N/A`, explicando el motivo.

### Fase 2 — Análisis de viabilidad

El arquitecto analiza el repositorio existente y busca, entre otras cosas:
- componentes y módulos afectados;
- arquitectura y convenciones del proyecto;
- dependencias y acoplamientos;
- impacto en APIs, datos y compatibilidad;
- riesgos de seguridad y privacidad;
- impacto en despliegue, observabilidad y operación;
- pruebas y herramientas existentes;
- bloqueos técnicos o señales de alerta (*red flags*).

No implementa código. Debe justificar sus conclusiones con evidencias: ficheros, símbolos, comandos, resultados de tests o documentación del repositorio.

### Fase 3 — Planificación técnica y aprobación

El arquitecto prepara un plan ordenado que incluya:
- pasos de implementación;
- ficheros, módulos y contratos afectados;
- cambios de API o datos;
- compatibilidad y migraciones;
- estrategia de pruebas;
- riesgos, dependencias y rollback;
- trazabilidad entre requisitos y tareas.

Debe formular todas las preguntas bloqueantes antes de pedir aprobación. La implementación no empieza hasta que una persona aprueba el plan. Se guarda la versión y el hash del plan aprobado.

### Fase 4 — Implementación

El agente developer trabaja en un worktree dedicado, no directamente sobre el checkout de trabajo del usuario.

Puede usar subagentes y skills cuando sean útiles. Debe:
- seguir el plan aprobado;
- respetar convenciones del repositorio;
- implementar los cambios y sus tests;
- evitar ampliar el alcance;
- detenerse y preguntar si descubre una ambigüedad o un cambio de alcance;
- registrar ficheros modificados, comandos ejecutados y limitaciones.

No crea ni publica el MR por su cuenta.

### Fase 5 — Testing

Se ejecutan las pruebas adecuadas al proyecto:
- unit tests;
- integration tests;
- Testcontainers cuando el proyecto los use o el cambio los requiera;
- regresión;
- E2E y pruebas de seguridad/performance cuando sean relevantes.

El informe debe guardar comandos, resultados y fallos. Un test que no se ha podido ejecutar no se debe presentar como superado.

### Fase 6 — Revisión independiente

Un reviewer distinto del developer revisa el resultado frente a:
- snapshot original de la issue (Jira o GitHub Issues);
- snapshot exacto del SDD;
- informe de viabilidad;
- plan aprobado;
- diff completo;
- evidencias de testing;
- decisiones tomadas durante la ejecución.

Debe comprobar exactitud funcional, arquitectura, seguridad, errores, mantenibilidad, compatibilidad y suficiencia de los tests.

Resultados:
- `APPROVED`: puede avanzar.
- `CHANGES_REQUESTED`: vuelve a implementación con findings concretos.
- Los findings se clasifican como `critical`, `high`, `medium`, `low` o `info`.

El número de ciclos de revisión es limitado. El reviewer no implementa sus propias correcciones ni aprueba automáticamente porque los tests pasen.

**Independencia:** para el POC se usan IDs de modelo distintos, pero inicialmente todos los modelos seleccionados pertenecen al proveedor OpenCode. Esto proporciona separación de modelos, no independencia de proveedor. Para cambios de alto riesgo se debe exigir revisión humana. En una etapa posterior conviene incorporar un reviewer de otro proveedor.

### Fase 7 — Creación del Merge Request / Pull Request

Tras superar las puertas de calidad y recibir la aprobación requerida, el publisher crea el MR (GitLab) o PR (GitHub) en el repositorio derivado del `origin` del working folder.

La descripción debe incluir:
- issue (Jira o GitHub Issues) y enlace;
- revisión/commit del SDD;
- requisitos y criterios de aceptación cubiertos;
- resumen de los cambios y componentes afectados;
- tests ejecutados y resultados;
- resultado de la revisión independiente;
- riesgos, limitaciones y notas de migración/rollback;
- estimación orientativa del tiempo de revisión humana.

La estimación de revisión no es una medición objetiva. Debe ser un rango razonado según tamaño del diff, complejidad, riesgo y número de componentes afectados.

Antes de crear el MR/PR, se comprueba si ya existe uno para esa issue/rama para evitar duplicados.

### Fase 8 — Notificación (Microsoft Teams, Google Chat o Telegram)

Cuando el MR/PR está creado, se envía una notificación al canal global configurado (`NOTIFICATION_PROVIDER=teams|google_chat|telegram`) con:
- referencia de la issue;
- título y URL del MR/PR;
- resumen breve;
- estado de tests y revisión.

Se registra el identificador de la notificación para facilitar reintentos idempotentes.

## 4. Human-in-the-loop

La interacción humana no debe ser un caso excepcional ni provocar que se pierda el contexto.

Ejemplos:
- la especificación no aclara el comportamiento ante un caso límite;
- el arquitecto detecta dos alternativas técnicas con consecuencias diferentes;
- el plan necesita una decisión de producto;
- durante la implementación aparece una dependencia no prevista;
- el reviewer detecta un riesgo que requiere aceptación explícita;
- se requiere aprobación antes de publicar el MR.

Cuando una fase necesita una respuesta:
1. el coordinador registra la pregunta, su contexto y las opciones si las hay;
2. crea un decision gate asociado a la Task;
3. deja la ejecución en estado `WAITING_FOR_HUMAN`;
4. al recibir la respuesta, la registra como decisión;
5. reanuda la fase o invalida y repite las fases que dependan de esa decisión.

El tiempo esperando a una persona **no consume reintentos de ejecución**. Sí puede existir un timeout de espera configurable para avisar o escalar, sin confundirlo con un fallo del agente.

## 5. Arquitectura

### 5.1 Separación entre Factory Core y runtime

```text
Issue (Jira / GitHub Issues) ──┐
                                v
  Factory Core (contratos, estados, políticas, SDD, agentes)
       |
       v
  Runtime Adapter (Orca en el POC)
       |
       +── Runs / Tasks / Workers / Gates / Messages
       +── OpenCode CLI
       +── Worktrees
       |
       +── Working folder origin ──> GitLab / GitHub (MR/PR)
       +── Global config (factory.env: credenciales y proveedores)
       |
       v
 GitLab MR / GitHub PR ──> Teams / Google Chat
```

**Factory Core** contiene la definición portable:
- workflow lógico;
- estados y transiciones;
- contratos de entrada/salida;
- instrucciones de agentes;
- plantilla y reglas SDD;
- políticas de reintentos y timeouts;
- quality gates;
- scripts y validaciones reutilizables.

**Orca Adapter** traduce esa definición a primitivas de Orca:
- Runs;
- Tasks y dependencias;
- workers supervisados;
- worktrees;
- mensajes entre agentes;
- decision gates;
- lectura e inspección de resultados;
- recuperación de operaciones.

El YAML `factory-spec/workflows/issue-to-mr.yaml` es un contrato declarativo propio de este proyecto. **No es un fichero de workflow nativo que Orca importe o ejecute automáticamente.** El coordinador determinista `scripts/factory_coordinator.py` implementa ese contrato: crea Tasks/workers en Orca, valida artefactos y evidencias, ejecuta tests y publisher/notifier, persiste estado y reanuda el flujo.

### 5.2 Por qué Orca para el POC

Se ha elegido Orca para acelerar la primera versión y aprovechar sus mecanismos existentes de ejecución y supervisión. No se construirá un motor de orquestación propio en esta etapa.

Según la CLI local facilitada para Orca 1.4.319, están disponibles comandos para:
- crear y enlazar Runs;
- crear y listar Tasks;
- declarar dependencias;
- iniciar workers supervisados;
- seleccionar agente, modelo y nivel de razonamiento;
- asignar worktrees;
- inspeccionar y leer workers;
- enviar y responder mensajes;
- crear y resolver decision gates;
- reanudar la coordinación de un Run.

Un Run es un namespace y un inbox de coordinación; **no programa por sí solo el workflow**. El coordinador es responsable de crear Tasks, lanzar workers, verificar resultados y decidir el siguiente paso.

### 5.3 Entorno de referencia

El POC se está preparando para este entorno local:

| Componente | Versión / valor |
|---|---|
| Sistema operativo | openSUSE Linux |
| Orca IDE | 1.4.319 |
| CLI de Orca | `orca-ide` |
| Agente instalado en Orca | `opencode2` |
| OpenCode | 2.4.5 |
| CLI de OpenCode | `opencode` |

Los comandos y opciones del adaptador se han basado en la salida de ayuda de esta instalación. Antes de usar otra versión, hay que comprobar compatibilidad.

## 6. Agentes y responsabilidades

La separación inicial de responsabilidades es:

| Rol | Responsabilidad |
|---|---|
| `factory-coordinator` | Mantener estado, coordinar fases, validar evidencias y gestionar preguntas/reanudación |
| `spec-validator` | Validar la issue (Jira/GitHub) y el SDD |
| `architect` | Viabilidad y planificación técnica |
| `developer` | Implementar y corregir findings |
| `independent-reviewer` | Revisar diff y cumplimiento sin implementar |

Publisher y notifier están implementados como adaptadores deterministas del coordinador (`scripts/publish_scm.py` y `scripts/notify.py`), no como workers LLM; igualmente, la fase de testing es un runner determinista que ejecuta los comandos aprobados del plan. Los roles de validación, viabilidad, planificación, implementación y revisión sí se ejecutan como workers supervisados de Orca.

La separación de responsabilidades es más importante que el número de bots. El agente que implementa no debe ser quien certifique la calidad de su propio trabajo.

## 7. Modelos: configuración gratuita inicial

El requisito actual es no depender de una cuenta de pago. Por ello, el repositorio utiliza IDs gratuitos de OpenCode que aparecieron en la salida local de `opencode models`.

Asignación provisional:

| Rol | Modelo configurado |
|---|---|
| Coordinador | `opencode/mimo-v2.6-flash-free` |
| Validador SDD | `opencode/hy4-flash-free` |
| Arquitecto | `opencode/deepseek-v4.1-flash-free` |
| Developer | `opencode/big-pickle` |
| Reviewer | `opencode/nemotron-3.5-super-vl-free` |

Los modelos están definidos en `factory-spec/models.yaml`. La asignación es un punto de partida que debe evaluarse con tareas reales; no representa un benchmark ni una afirmación de superioridad.

Consideraciones:
- los catálogos gratuitos, cuotas y disponibilidad pueden cambiar;
- un modelo listado localmente no garantiza que esté disponible en todos los hosts de ejecución;
- Orca requiere condiciones específicas para selección de modelo OpenCode: worktree existente, CLI verificado en el host y modelo disponible;
- se debe comprobar `opencode models` en el host donde se ejecutará el worker;
- si un modelo deja de estar disponible, cambiar la configuración, no los prompts ni los contratos;
- la revisión independiente actual es a nivel de modelo, no de proveedor.

Otros modelos gratuitos observados en el entorno y que pueden evaluarse:
`opencode/flint-v1.1-free`, `opencode/iceman-free`, `opencode/muse-ember-1.1-free`, `opencode/nemotron-3.5-lightning-free` y `opencode/subq-savant-1.4-free`.

Los modelos locales Ollama también están instalados, pero no se han seleccionado porque la configuración solicitada para este POC es usar modelos gratuitos de OpenCode.

## 8. SDD — fuente de verdad funcional

Cada issue debe tener un SDD Markdown propio **en el repositorio objetivo** (el repositorio de aplicación que la fábrica va a modificar). El snapshot de la issue **no** se prepara a mano: al crear el Run, la fábrica lo obtiene automáticamente del tracker global configurado (Jira o GitHub Issues) y lo congela junto con el SDD en `.factory/runs/<repo-id>/<issue>/inputs/`:

```text
.factory/runs/<repo-id>/<issue>/inputs/
  issue.json     # snapshot normalizado y provider-neutral de la issue
  issue.md       # snapshot legible de la issue (descripción, comentarios, enlaces)
  sdd.md         # copia inmutable del SDD
```

El SDD se localiza en el working folder por convención; también se puede pasar explícitamente con `--sdd PATH`:

- `specs/<ISSUE>/spec.md` o `specs/<ISSUE>.md`
- `docs/specs/<ISSUE>.md` o `docs/specs/<ISSUE>/spec.md`
- para issues numéricas de GitHub, una coincidencia única de `specs/NNN-*.md` o `docs/specs/NNN-*.md` (NNN con 3 dígitos, p. ej. issue 1 -> `docs/specs/001-promo-codes.md`)

El SDD define el problema, el comportamiento esperado, requisitos, criterios de aceptación, restricciones y pruebas. La issue (Jira o GitHub) debe enlazarlo.

La plantilla está en `factory-spec/sdd/spec-template.md`.

Principios:
- el SDD aprobado es la fuente de verdad funcional;
- el plan técnico deriva del SDD, no lo sustituye;
- requisitos y criterios de aceptación tienen IDs estables;
- se permite `N/A` justificado para secciones irrelevantes;
- no se implementa con preguntas bloqueantes abiertas;
- al iniciar un Run se conserva un snapshot inmutable de la issue y del SDD;
- la revisión utiliza exactamente ese snapshot;
- si cambia el SDD durante una ejecución, hay que detectar el cambio y decidir qué fases quedan invalidadas.

No se ha elegido OpenSpec: se utilizará un formato SDD propio, sencillo y basado en Markdown.

## 9. Estado, evidencias y recuperación

Estados funcionales previstos:

- `SPEC_VALIDATION`
- `FEASIBILITY`
- `PLANNING`
- `WAITING_FOR_HUMAN`
- `IMPLEMENTATION`
- `TESTING`
- `INDEPENDENT_REVIEW`
- `MR_CREATION`
- `NOTIFICATION`
- `COMPLETED`
- `BLOCKED`
- `FAILED`

Cada fase tiene un contrato común:
- instrucciones;
- entradas;
- salidas esperadas;
- scripts previos/posteriores permitidos;
- validación y evidencias obligatorias;
- modelo y esfuerzo;
- timeout;
- política de reintentos;
- posibilidad de interacción humana.

Los artefactos de una ejecución deben persistirse, como mínimo:
- snapshots de la issue (Jira/GitHub) y del SDD;
- hash/revisión de la especificación;
- preguntas y respuestas humanas;
- informe de viabilidad;
- plan y aprobación;
- commits y diff;
- logs y resultados de tests;
- findings y decisión de revisión;
- URL/ID del MR/PR;
- recibo de la notificación (Teams o Google Chat);
- estado, intentos, timestamps y errores de cada fase.

La recuperación debe ser idempotente:
- no crear dos Runs para el mismo intento lógico;
- no crear Tasks o workers duplicados por una respuesta perdida;
- no publicar MRs duplicados;
- no repetir una mutación cuyo resultado es desconocido sin inspeccionarla;
- utilizar los mecanismos de recuperación de Orca y los identificadores de operación cuando corresponda.

El estado y los artefactos deben sobrevivir a reinicios del coordinador. La ubicación `.factory/runs/<repo-id>/<issue>/` (en el repositorio de la fábrica) es el punto inicial del POC; el prefijo `<repo-id>` evita colisiones entre repositorios con números de issue coincidentes (p. ej. `#1` en dos repos GitHub). Antes de producción se debe decidir su retención, backup y control de acceso.

## 10. Reintentos, timeouts y circuit breaker

Los valores iniciales están en `factory-spec/policies/` y son configurables.

Punto de partida:
- máximo de 3 intentos por fase;
- máximo de 2 ciclos de revisión;
- timeout general de fase de 45 minutos, con excepciones por fase;
- espera humana configurable (inicialmente 72 horas);
- timeout global de ejecución inicial de 24 horas.

Estos valores son defaults para experimentar, no límites universales. Deben ajustarse según el tamaño de los repositorios y el comportamiento real de los modelos.

Orca tiene mecanismos propios de protección/circuit breaker. No se deben eludir lanzando workers repetidamente. Si una operación devuelve un resultado desconocido, se inspecciona o se recupera mediante el identificador de reintento correspondiente; nunca se repite a ciegas como una operación nueva.

## 11. Seguridad y controles

La fábrica ejecuta código y accede a repositorios, por lo que debe tratarse como automatización privilegiada.

Controles mínimos:
- secretos en variables de entorno o secret manager, nunca en prompts, SDD o Git;
- credenciales propias de la fábrica (cuentas de servicio) y de privilegio mínimo para SCM (GitHub/GitLab), issue tracker (Jira/GitHub Issues) y notificación (Teams/Google Chat), almacenadas en `config/factory.env` (gitignored) o en un secret manager;
- worktrees aislados para cambios;
- scripts permitidos mediante allowlist y revisados;
- revisión de hooks de setup del repositorio antes de permitir su ejecución;
- no dar acceso de escritura o publicación a agentes que no lo necesitan;
- aprobación humana antes de publicar el MR en el POC;
- registrar acciones relevantes sin volcar tokens ni datos sensibles;
- considerar Jira/GitHub Issues, documentación, ficheros del repositorio y respuestas de agentes como entradas no confiables;
- no permitir que el agente implementador apruebe su propio trabajo.

Los workers deben ejecutarse con permisos y acceso a red adecuados al trabajo. El aislamiento de worktree no equivale por sí solo a un sandbox de seguridad completo.

## 12. Estructura del repositorio

```text
orca-software-factory/
├── README.md
├── factory-spec/
│   ├── sdd/
│   │   ├── README.md
│   │   └── spec-template.md
│   ├── agents/
│   │   ├── factory-coordinator.md
│   │   ├── spec-validator.md
│   │   ├── feasibility-architect.md
│   │   ├── technical-planner.md
│   │   ├── developer.md
│   │   ├── independent-reviewer.md
│   │   ├── publisher.md
│   │   └── notifier.md
│   ├── workflows/
│   │   └── issue-to-mr.yaml
│   ├── contracts/
│   │   ├── workflow-step.schema.json
│   │   └── agent-output.schema.json
│   ├── policies/
│   │   ├── retries.yaml
│   │   ├── timeouts.yaml
│   │   └── quality-gates.yaml
│   └── models.yaml
├── adapters/
│   └── orca/
│       ├── README.md
│       └── bin/
│           ├── factory-start
│           ├── factory-resume
│           ├── factory-dashboard
│           └── start-spec-validator
├── config/
│   └── factory.env.example
├── scripts/
│   ├── preflight.sh
│   ├── factory-common.sh
│   ├── factory_coordinator.py
│   ├── factory_dashboard.py
│   ├── publish_scm.py
│   ├── fetch_issue.py
│   ├── find_sdd.py
│   └── notify.py
├── tests/
│   ├── test_factory_e2e.py
│   └── test_factory_dashboard.py
├── examples/
│   └── sample-jira-123/
│       └── spec.md
└── .factory/
    └── runs/
        └── <repo-id>/
            └── <issue>/
```

## 13. Estado actual del POC

### Implementado y cubierto por pruebas

- Definición del flujo issue (Jira/GitHub) → SDD → plan → implementación → tests → revisión → MR/PR → notificación.
- Plantilla y reglas SDD, instrucciones de agentes, contratos JSON Schema, políticas de retries/timeouts/quality gates y modelos configurables.
- Configuración global única (`config/factory.env`) con credenciales propias de la fábrica, sin configuración por proyecto.
- `factory-start`: **único comando necesario para arrancar** con `--workdir` + `--issue` (`--objective`, `--tracker` y `--sdd` son opcionales). Carga la configuración global, deriva el SCM del `origin`, obtiene el snapshot de la issue (Jira REST API v2 o GitHub Issues API), localiza y congela el SDD, crea el Run de Orca, inicializa el estado y lanza el coordinador. Con `--no-worker` solo prepara snapshots, Run y estado.
- `factory-resume`: reanuda un Run existente tras una puerta humana, una interrupción/reinicio o un fallo reintentable. Acepta `--approve`, `--reject`, `--answer`, `--answer-file` y `--retry`; también recoge una decision gate resuelta directamente en Orca.
- `start-spec-validator`: alias de compatibilidad que delega en `factory-resume` (ya no crea Tasks ni workers por su cuenta).
- `scripts/factory_coordinator.py`: motor determinista del workflow. Gestiona estado atómico (`state.json`, `events.jsonl`), descubre y reutiliza Tasks/dispatches tras reinicios, valida contratos y evidencias de cada fase, aplica reintentos/backoff/timeouts, crea worktrees de implementación mediante Orca, captura commits/diff, ejecuta tests con allowlist, aplica ciclos de revisión acotados, detecta cambios del SDD durante la ejecución, publica con aprobación humana y notifica con recibo idempotente.
- `scripts/publish_scm.py`: push autenticado sin exponer tokens en argumentos/logs y creación idempotente de PR en GitHub o MR en GitLab (reutiliza uno existente para la misma rama).
- `scripts/notify.py`: envío a Microsoft Teams o Google Chat con recibo JSON (`notification.json`).
- `scripts/fetch_issue.py`, `scripts/find_sdd.py` y `scripts/factory-common.sh`: carga de issue/SDD y resolución global de origen/tracker/notificación.
- `tests/test_factory_e2e.py`: pruebas de extremo a extremo con `orca-ide` simulado, git real (repo + remoto bare) y servidor HTTP simulado. Cubren: happy path GitHub/Google Chat, preguntas + ciclo de revisión, agotamiento de ciclos de revisión, fallo de tests que vuelve a implementación, rechazo de plan, rechazo de publicación, reintento de notificación sin duplicar PR, payload Teams, MR GitLab, issue Jira, detección de cambio de SDD, `--no-worker` + resume, interrupción del coordinador sin duplicar Tasks/dispatches, fallo de worker con reintentos y validación de allowlist de comandos.

### Pendiente de validar en el entorno real / mejoras

1. **Proveedores reales:** validar credenciales y permisos contra GitHub, GitLab, Jira, Teams y Google Chat reales; rate limits, paginación, SSO/2FA, proxies corporativos y límites de API.
2. **Orca/OpenCode reales:** ejecutar tareas representativas con los modelos gratuitos configurados y comprobar cuotas, disponibilidad y posibles cambios de formato de la CLI de Orca.
3. **Jira/GitHub Issues:** los clientes cubren descripción, comentarios, etiquetas y enlaces básicos; los adjuntos de Jira no se descargan y pueden requerir validación adicional. Un `origin` GitLab no soporta GitHub Issues: debe usarse una issue Jira.
4. **Espera humana:** el estado `WAITING_FOR_HUMAN` no caduca ni escala automáticamente; la política de 72 h es orientativa y requiere un mecanismo externo de aviso/cierre si se desea.
5. **Observabilidad:** `events.jsonl` y los recibos permiten auditar la ejecución, pero no hay todavía métricas agregadas, costes ni panel de seguimiento.
6. **Seguridad:** el aislamiento de worktree no es un sandbox completo; hay que restringir permisos de los workers, revisar hooks de setup y ejecutar los tests aprobados en un entorno controlado. La allowlist de comandos y el rechazo de metacaracteres de shell reducen riesgos, pero el código del repositorio se ejecuta con los permisos del host.
7. **Retención y limpieza:** `.factory/runs/` y los worktrees/ramas de implementación no se limpian automáticamente; hay que definir retención, backup y control de acceso antes de producción.
8. **Adaptadores alternativos:** el núcleo está separado de Orca, pero solo existe adaptador Orca.

## 14. Cómo empezar en el entorno local

### 14.1 Prerrequisitos

- openSUSE Linux;
- Orca IDE 1.4.319 y CLI `orca-ide`;
- OpenCode 2.4.5;
- agente Orca instalado `opencode2`;
- `git`, `jq`, `python3` y `sha256sum`;
- un repositorio de aplicación (working folder) con remoto `origin` apuntando a GitHub o GitLab;
- credenciales propias de la fábrica para el SCM, el issue tracker y el canal de notificación;
- un SDD para la issue (en ruta convencional o pasado con `--sdd`).

Comprobar:

```bash
orca-ide --version
orca-ide agent installed
orca-ide orchestration --help
opencode --version
opencode models
git --version
jq --version
python3 --version
```

La orquestación de Orca puede requerir que la funcionalidad experimental correspondiente esté habilitada en la configuración de Orca.

### 14.2 Configuración global única (sin configuración por proyecto)

Este repositorio (`orca-software-factory`) es la **fábrica**: contiene la definición del proceso, instrucciones de agentes, contratos, políticas, modelos, adaptador de Orca y el estado de las ejecuciones en `.factory/runs/<repo-id>/<issue>/`. No se copia en los repositorios de aplicación.

Todos los proyectos viven en los mismos recursos y la fábrica usa sus propias credenciales de servicio. Por eso **no existe configuración por proyecto**: hay un único `config/factory.env`. En cada ejecución solo se pasa la carpeta de trabajo y el ID de la issue:

- **Repositorio SCM:** se deriva del `origin` del working folder (se admiten URLs HTTPS, SSH y scp-like). El host debe coincidir con `GITHUB_HOST` (por defecto `github.com`) o con el host de `GITLAB_BASE_URL`; la ruta del proyecto se obtiene del remoto y se usa el token global del proveedor (`GITHUB_TOKEN` o `GITLAB_TOKEN`). De ahí sale también el `<repo-id>` del directorio de ejecución (`<host>__<ruta-con-__>`), que evita colisiones entre repos con el mismo número de issue.
- **Issue tracker:** se infiere del ID de issue. Una clave Jira (`PROJ-123`) usa la configuración global de Jira (`JIRA_BASE_URL`, `JIRA_TOKEN`, `JIRA_EMAIL` opcional); no hace falta project key. Un número (`42` o `#42`) usa GitHub Issues en el repositorio GitHub del `origin` con `GITHUB_TOKEN`. Se puede forzar con `--tracker jira|github`.
- **Notificación:** proveedor global `NOTIFICATION_PROVIDER=teams|google_chat|telegram`; si se omite, se infiere cuando solo hay un canal configurado. Telegram funciona con cuenta personal usando un bot de BotFather (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`).
- **Alcance de la ejecución:** validación, viabilidad, planificación y revisión usan el working folder objetivo; la implementación se ejecuta en un worktree dedicado creado por Orca (`factory/<issue>-<run>`), donde el coordinador captura commits/diff y ejecuta los tests aprobados. Las instrucciones de rol, snapshots y directorio de salida se pasan por ruta absoluta, porque el worktree no contiene `factory-spec/`.

No copies `factory-spec/` ni `adapters/` en el repositorio objetivo.

### 14.3 Preparar `config/factory.env`

```bash
cp config/factory.env.example config/factory.env
```

Editar los valores necesarios. El fichero real `config/factory.env` está en `.gitignore` y no debe commitearse. Los scripts `factory-start`, `factory-resume` y el coordinador lo cargan (se puede cambiar la ruta con `FACTORY_ENV_FILE`); las variables ya presentes en el entorno tienen prioridad sobre el fichero. El cargador no ejecuta el fichero, solo lee pares `KEY=VALUE`.

Variables globales principales:

| Variable | Uso |
|---|---|
| `GITHUB_TOKEN` | Credencial de servicio de la fábrica para GitHub (SCM y GitHub Issues) |
| `GITHUB_HOST`, `GITHUB_API_URL` | Host GitHub (`github.com` por defecto) y endpoint API (`https://api.github.com` por defecto; cambiar para GitHub Enterprise) |
| `GITLAB_TOKEN`, `GITLAB_BASE_URL` | Credencial de servicio de GitLab y URL base de la instancia GitLab |
| `JIRA_BASE_URL`, `JIRA_TOKEN` | Instancia Jira global y credencial de servicio |
| `JIRA_EMAIL` | Opcional: si está definido se usa Basic auth (`email:token`, típico de Jira Cloud); si no, Bearer (PAT en Jira Server/Data Center) |
| `NOTIFICATION_PROVIDER` | `teams`, `google_chat` o `telegram` |
| `TEAMS_WEBHOOK_URL`, `GOOGLE_CHAT_WEBHOOK_URL` | Webhooks de notificación (el del proveedor seleccionado) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Credenciales del bot y chat de destino para Telegram |
| `TELEGRAM_API_BASE_URL` | Opcional: override del endpoint de la Bot API (`https://api.telegram.org`) |
| `DEFAULT_BASE_BRANCH` | Rama base por defecto (`main`) |
| `FACTORY_MAX_PHASE_ATTEMPTS`, `FACTORY_MAX_REVIEW_CYCLES` | Límites de reintentos y ciclos de revisión |
| `FACTORY_BACKOFF_SECONDS` | Backoff entre reintentos, p. ej. `10,30,90` |
| `FACTORY_POLL_INTERVAL_SECONDS`, `FACTORY_PHASE_TIMEOUT_SECONDS`, `FACTORY_WORKER_START_TIMEOUT_SECONDS` | Polling y timeouts de workers |
| `FACTORY_TEST_ALLOWLIST`, `FACTORY_TEST_COMMAND_TIMEOUT_SECONDS` | Allowlist de ejecutables para `test_commands` del plan y timeout por comando |
| `FACTORY_NOTIFY_TIMEOUT_SECONDS` | Timeout del webhook de notificación |
| `FACTORY_GIT_AUTHOR_NAME`, `FACTORY_GIT_AUTHOR_EMAIL` | Identidad de los commits creados por el coordinador |
| `FACTORY_AGENT_CLI` | Override opcional del agente Orca (por defecto `opencode2`) |

Los modelos por rol se pueden sobrescribir con `FACTORY_SPEC_VALIDATOR_MODEL`, `FACTORY_ARCHITECT_MODEL`, `FACTORY_DEVELOPER_MODEL` e `FACTORY_INDEPENDENT_REVIEWER_MODEL`; si no, se usan los de `factory-spec/models.yaml`. Comprobar que los IDs gratuitos siguen apareciendo en `opencode models` en el host donde se lanzarán los workers.

### 14.4 Ejecutar comprobaciones

```bash
./scripts/preflight.sh
```

### 14.5 Arrancar el flujo completo con un solo comando

Desde el directorio del repositorio de la fábrica, por ejemplo para `simple-pos`:

```bash
./adapters/orca/bin/factory-start \
  --workdir ~/workspace/simple-pos \
  --issue 1
```

- `--workdir` (alias `--repo`) es la carpeta de trabajo del repositorio objetivo; su `origin` determina GitHub/GitLab y el repositorio.
- `--issue 1` (o `#1`) busca la issue 1 en GitHub Issues del repositorio del `origin`. Para Jira usar `--issue PROJ-123`. `--tracker jira|github` fuerza el tracker; para un `origin` GitLab debe usarse una issue Jira.
- El SDD se busca por convención en el working folder (`specs/PROJ-123/spec.md`, `docs/specs/001-*.md`, etc.); si está en otra ruta, pasar `--sdd /ruta/al/spec.md`.
- `--objective` es opcional; por defecto se usa la referencia y el título de la issue.
- `--no-worker` solo congela snapshots, crea el Run e inicializa el estado sin lanzar el coordinador.

El comando valida la configuración global y el repositorio, resuelve el `origin`, descarga la issue con `scripts/fetch_issue.py`, localiza y copia el SDD y guarda snapshots y hashes en `.factory/runs/<repo-id>/<issue>/inputs/` (`issue.json`, `issue.md`, `sdd.md`). Después crea el Run de Orca, inicializa `state.json` y ejecuta el coordinador hasta que necesita intervención humana o termina. El coordinador:

1. valida la especificación (`spec_validation`);
2. analiza viabilidad (`feasibility`);
3. prepara el plan (`planning`) y **se detiene para aprobación humana**;
4. tras aprobar, crea un worktree Orca dedicado, implementa y captura commits/diff (`implementation`);
5. ejecuta los `test_commands` aprobados del plan (`testing`); si fallan, vuelve a implementación;
6. ejecuta revisión independiente (`independent_review`); si hay `CHANGES_REQUESTED`, vuelve a implementación dentro del límite de ciclos;
7. pide **aprobación humana antes de publicar** y crea/actualiza la rama remota + PR (GitHub) o MR (GitLab) (`mr_creation`);
8. envía la notificación global (`notification`) y marca `COMPLETED`.

Artefactos por ejecución:

```text
.factory/runs/<repo-id>/<issue>/
  run.json            # metadatos de la ejecución y SCM/tracker
  state.json          # estado reanudable, intentos, gates, decisiones
  events.jsonl        # registro de eventos
  inputs/             # snapshots congelados: issue.json/md, sdd.md
  outputs/<phase>/    # artefactos vigentes y logs de tests
  outputs/history/    # artefactos archivados por intento
  tasks/              # especificaciones enviadas a cada Task/worker
  receipts/           # recibos de Orca, gate y operaciones
  approved/           # plan aprobado y approval.json con hash
```

Si la ejecución se interrumpe o se reinicia el proceso, volver a ejecutar `factory-resume` reutiliza el estado, los Tasks/dispatches existentes y los recibos, sin duplicar workers ni publicaciones.

### 14.6 Puertas humanas, respuestas y reintentos

Cuando el coordinador se detiene mostrará el estado y los comandos exactos. En general:

```bash
# Aprobar el plan o la publicación del MR/PR
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --approve

# Rechazar una aprobación con motivo
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 \
  --reject --answer "Falta cubrir el caso X"

# Responder preguntas de validación/viabilidad/planificación/implementación
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 \
  --answer "El comportamiento esperado es ..."
# o desde fichero:
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 \
  --answer-file /ruta/respuesta.md

# Reintentar la fase actual después de corregir configuración/credenciales
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --retry
```

- Si la decision gate ya se resolvió directamente en Orca, `factory-resume` sin flags recoge la resolución y continúa.
- `factory-resume` sin flags también sirve para reanudar una ejecución interrumpida.
- `start-spec-validator` se mantiene como alias de compatibilidad y delega en `factory-resume`; ya no crea Tasks/workers duplicados.
- Para consultar el estado sin modificarlo: `python3 scripts/factory_coordinator.py status --run-dir .factory/runs/<repo-id>/<issue>`.
- Inspeccionar el detalle en Orca con `worker-list`, `worker-show --dispatch <id>`, `task-list --run <id> --full`, etc.

### 14.7 Notificaciones

La fase de notificación es automática tras publicar el MR/PR. El adaptador `scripts/notify.py` usa el proveedor global configurado (`teams`, `google_chat` o `telegram`), escribe el recibo en `outputs/notification/notification.json` y evita reenvíos si ya existe un recibo 2xx.

Para Telegram (válido con cuenta personal):

1. En Telegram, habla con `@BotFather`, ejecuta `/newbot` y copia el token en `TELEGRAM_BOT_TOKEN`.
2. Envía un mensaje al bot (o añádelo a un grupo) y obtén tu chat ID, por ejemplo con `curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates"` buscando `chat.id`.
3. Pon `TELEGRAM_CHAT_ID=<id>` y `NOTIFICATION_PROVIDER=telegram` en `config/factory.env`.

El token y el chat ID no se escriben en los recibos ni en los artefactos de la ejecución. También se puede invocar `notify.py` manualmente:

```bash
python3 scripts/notify.py \
  --env-file config/factory.env \
  --title "Issue lista para revisión" \
  --text "El MR está preparado: https://..." \
  --output .factory/runs/<repo-id>/<issue>/outputs/notification/notification.json
```

El recibo JSON incluye proveedor, estado HTTP, timestamp y hash del payload, sin exponer el webhook ni tokens.

### 14.8 Pruebas y limitaciones actuales

Ejecutar la suite de integración simulada:

```bash
python3 -m py_compile scripts/factory_coordinator.py scripts/factory_dashboard.py scripts/publish_scm.py scripts/fetch_issue.py scripts/find_sdd.py scripts/notify.py
bash -n adapters/orca/bin/factory-start adapters/orca/bin/factory-resume adapters/orca/bin/factory-dashboard adapters/orca/bin/start-spec-validator scripts/factory-common.sh
python3 tests/test_factory_e2e.py
python3 tests/test_factory_dashboard.py
```

Limitaciones y advertencias antes de producción:

- La suite usa Orca simulado, git real local y servidores HTTP simulados para GitHub/GitLab/Jira/Teams/Google Chat/Telegram. Hay que validar credenciales, permisos, rate limits, proxies y respuestas reales de cada proveedor.
- Un `origin` GitLab no soporta GitHub Issues; usar una issue Jira.
- La espera humana no caduca ni escala automáticamente (la política de 72 h es orientativa); requiere un mecanismo externo si se desea.
- Los workers ejecutan código y tests en el host con los permisos de la fábrica; la allowlist y el rechazo de metacaracteres reducen riesgo, pero no sustituyen un sandbox real.
- `.factory/runs/` y los worktrees/ramas no se limpian automáticamente; definir retención y backups.
- La configuración es global por diseño: cambiar `config/factory.env` afecta a todos los repositorios.

### 14.9 Dashboard visual del progreso

`adapters/orca/bin/factory-dashboard` sirve un dashboard web local, de solo lectura, que resume el progreso de las ejecuciones de la fábrica desde los artefactos (`.factory/runs/<repo-id>/<issue>/`) y, de forma best-effort, consulta el estado de los Tasks/Workers de Orca mediante `orca-ide orchestration task-list` / `worker-list`.

Desde el directorio de la fábrica:

```bash
# todas las ejecuciones; la última se muestra por defecto
./adapters/orca/bin/factory-dashboard
# una ejecución concreta
./adapters/orca/bin/factory-dashboard --run-dir .factory/runs/<repo-id>/<issue>
# combinado con los argumentos habituales de factory-start/resume
./adapters/orca/bin/factory-dashboard --workdir ~/workspace/simple-pos --issue 1
```

Opciones: `--port` (por defecto 8765; `--port 0` elige un puerto libre), `--host`, `--run-dir`, `--workdir`/`--issue`, `--open` (abre la URL en una pestaña del navegador integrado de Orca cuando `orca-ide` está disponible; por defecto se abre solo si la terminal de Orca está activa).

El dashboard muestra: estado global y % de progreso, las fases del flujo con estado, intentos y informes por fase (resumen, hallazgos, preguntas, enlaces al informe), el intento activo con task/dispatch de Orca, los workers y sus estados, artefactos con vista previa, la línea de tiempo de eventos, y para las puertas humanas los comandos `factory-resume` listos para copiar (aprobar/rechazar/responder/reintentar).

Endpoints del servidor local: `/` (UI), `/api/runs`, `/api/state?run=<id>`, `/api/artifact?run=<id>&rel=<ruta>`, `/api/health`.

```bash
python3 tests/test_factory_dashboard.py   # pruebas del payload y la API
```

## 15. Decisiones de diseño tomadas

- **SDD propio en Markdown**, no OpenSpec.
- **Orca como runtime inicial** para acelerar el POC.
- **Arquitectura agnóstica al runtime**: el core no debe depender de Orca.
- **OpenCode 2 (`opencode2`) como primer agente CLI**.
- **Modelos gratuitos OpenCode** mientras no haya cuenta de pago.
- **Cinco responsabilidades principales** para evitar multiplicar bots permanentes.
- **Reviewer separado del developer**, con la limitación actual de compartir proveedor.
- **Aprobación humana del plan** antes de implementar.
- **Aprobación humana antes de publicar el MR** en esta etapa.
- **Evidencias obligatorias** antes de pasar de fase.
- **Reintentos y timeouts configurables**, sin contar la espera humana como intento fallido.
- **Sin motor propio de workflows en el POC**.
- **Configuración global única**, sin configuración por proyecto: un `factory.env` con credenciales propias de la fábrica; el repositorio SCM se deriva del `origin` del working folder y el tracker se resuelve a partir del ID de issue.
- **Fuentes de issue intercambiables**: Jira o GitHub Issues.
- **Destinos SCM intercambiables**: GitLab (MR) o GitHub (PR), derivados del `origin`.
- **Canales de notificación intercambiables**: Microsoft Teams o Google Chat.

## 16. Evolución prevista

Los hitos 1–6 están implementados en el POC y cubiertos por la suite de integración simulada; el trabajo pendiente es su validación y endurecimiento contra servicios reales:

### Hito 1 — POC de orquestación local
Run, Tasks, worker OpenCode, validación SDD y lectura de resultados en Orca. **Implementado.**

### Hito 2 — Human-in-the-loop
Preguntas, decision gates, respuestas y reanudación sin perder contexto. **Implementado.**

### Hito 3 — Flujo de ingeniería
Viabilidad, planificación, aprobación, worktrees, implementación y tests. **Implementado.**

### Hito 4 — Revisión de calidad
Reviewer separado, trazabilidad de requisitos, findings y ciclos de corrección limitados. **Implementado.**

### Hito 5 — Integraciones
Jira/GitHub Issues, GitLab/GitHub y Teams/Google Chat/Telegram con credenciales de mínimo privilegio e idempotencia. **Implementado con pruebas simuladas; pendiente validación real.**

### Hito 6 — Endurecimiento
Recuperación tras reinicios, logs de eventos, controles de seguridad y pruebas de fallos. **Implementado en lo funcional; pendiente observabilidad agregada, sandbox y retención.**

### Hito 7 — Portabilidad
Implementar un segundo runtime adapter para demostrar que el Factory Core puede reutilizarse sin cambiar SDD, agentes, contratos ni workflow lógico. **Pendiente.**

---

## 17. Principio rector

La fábrica no debe limitarse a encadenar prompts ni a confiar en que un agente diga que ha terminado. Debe comportarse como un proceso de ingeniería: requisitos trazables, decisiones explícitas, aislamiento, evidencias, pruebas, revisión independiente y aprobación humana en los puntos adecuados.

**El objetivo no es que la IA produzca código lo más rápido posible; es que entregue un cambio verificable, comprensible y revisable, con un nivel de control compatible con el desarrollo profesional de software.**
