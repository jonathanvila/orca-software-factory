# AI Software Factory — Orca POC

> **Propósito:** convertir una issue (de Jira o GitHub Issues) y su especificación SDD en un Merge Request de GitLab o Pull Request de GitHub, implementado, probado y revisado por agentes de IA, con intervención humana cuando sea necesaria y notificación final en Microsoft Teams o Google Chat.

Este documento explica el problema que resuelve el proyecto, la arquitectura, el flujo funcional, las decisiones de diseño, las responsabilidades de los agentes, la configuración actual y el camino previsto para evolucionar el POC hacia una solución más completa.

---

## 1. Resumen ejecutivo

La AI Software Factory automatiza de forma controlada el ciclo que va desde una petición de cambio de software hasta una propuesta de código lista para revisión humana.

La entrada es una issue de **Jira o GitHub Issues** que debe enlazar con una especificación **SDD (Software Design Description)** en Markdown. La fábrica comprueba primero que la petición esté suficientemente definida; después analiza si el cambio es viable en el repositorio existente, prepara un plan técnico, solicita aprobación humana, implementa el cambio en un entorno aislado, ejecuta pruebas y somete el resultado a una revisión independiente. Si todas las puertas de calidad se superan, prepara un Merge Request/Pull Request en GitLab o GitHub y avisa por Microsoft Teams o Google Chat.

La solución se construye inicialmente sobre **Orca IDE como motor de orquestación** y **OpenCode como CLI de agentes**. Esta elección permite obtener un POC rápido aprovechando capacidades existentes de Orca: Runs, Tasks, workers supervisados, dependencias, worktrees, mensajería y decision gates.

**Orca no debe convertirse en una dependencia del núcleo funcional.** La definición del proceso, las instrucciones de los agentes, los contratos, el SDD, las políticas y los criterios de calidad se mantienen independientes del runtime. La integración específica de Orca vive en `adapters/orca/`. En el futuro se podrá sustituir Orca por otro motor sin tener que rediseñar la fábrica completa.

Este repositorio es un **starter POC**: contiene la estructura, los contratos iniciales, instrucciones, políticas y scripts de arranque. No debe confundirse con una integración de producción ya terminada. La carga de la issue desde Jira o GitHub Issues y la detección del repositorio a partir del `origin` ya están implementadas para la fase de validación; el publisher (GitLab/GitHub), el notifier (Teams/Google Chat) y el coordinador que ejecuta y reanuda todas las fases deben completarse y probarse en el entorno objetivo.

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

### Fase 8 — Notificación (Microsoft Teams o Google Chat)

Cuando el MR/PR está creado, se envía una notificación al canal global configurado (`NOTIFICATION_PROVIDER=teams|google_chat`) con:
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

El YAML `factory-spec/workflows/issue-to-mr.yaml` es un contrato declarativo propio de este proyecto. **No es un fichero de workflow nativo que Orca importe o ejecute automáticamente.** El coordinador/adaptador debe interpretarlo y ejecutar las operaciones correspondientes.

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

Se han añadido instrucciones separadas para publisher y notifier como base para las integraciones posteriores. No es necesario mantener un bot permanente por cada operación: algunos roles pueden ejecutarse como workers efímeros o ser asumidos por un agente según el diseño final.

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
│           └── start-spec-validator
├── config/
│   └── factory.env.example
├── scripts/
│   ├── preflight.sh
│   ├── factory-common.sh
│   ├── fetch_issue.py
│   ├── find_sdd.py
│   └── notify.py
├── examples/
│   └── sample-jira-123/
│       └── spec.md
└── .factory/
    └── runs/
        └── <repo-id>/
            └── <issue>/
```

## 13. Estado actual del POC

### Incluido en este repositorio

- definición inicial del flujo issue (Jira/GitHub) → MR/PR;
- plantilla y reglas SDD;
- instrucciones iniciales de agentes;
- contratos JSON Schema;
- políticas iniciales de retries, timeouts y quality gates;
- configuración provisional de modelos gratuitos OpenCode;
- configuración global única (`config/factory.env`) con credenciales propias de la fábrica, sin configuración por proyecto;
- documentación del adaptador Orca;
- script de preflight;
- `factory-start`: carga `factory.env`, deriva el repositorio SCM del `origin` del working folder, infiere el tracker a partir del ID de issue, obtiene el snapshot de la issue (Jira REST API v2 o GitHub Issues API), localiza el SDD, congela los snapshots en `.factory/runs/<repo-id>/<issue>/inputs/`, crea el Run/Task y **lanza automáticamente el worker de validación** (con `--no-worker` se puede omitir el lanzamiento);
- `start-spec-validator`: reintenta o relanza el worker de validación sobre el worktree del repositorio objetivo localizando el Run por working folder + issue;
- `scripts/notify.py`: envío de notificaciones al proveedor global configurado (`teams` o `google_chat`) con recibo JSON;
- ejemplo de SDD.

### Pendiente de implementar o validar

1. **Coordinador real:** interpretar el workflow, gestionar estados, crear Tasks y dependencias, iniciar workers, validar artefactos y avanzar fases.
2. **Reanudación completa:** recuperar Runs, gates, preguntas y workers después de reinicios.
3. **Issue tracker connectors:** validar en entornos reales los clientes básicos de Jira (Cloud/Server: autenticación, ADF, paginación, adjuntos) y GitHub Issues (paginación, rate limits, enlaces a SDD); manejar issue tracker seleccionado globalmente.
4. **Gestión de SDD:** validar la revisión del SDD y detectar cambios durante la ejecución (la localización inicial por convención/`--sdd` ya está implementada).
5. **Git integration:** crear worktrees/ramas, recoger diff, commits y estado del repositorio.
6. **Testing runner:** ejecutar comandos del proyecto con allowlist y conservar resultados.
7. **Reviewer loop:** devolver findings a implementación con un límite de ciclos.
8. **Publisher SCM:** crear MR (GitLab) o PR (GitHub) idempotente y generar la descripción completa.
9. **Notifier integration:** integrar `scripts/notify.py` en la fase de notificación y registrar `notification.json` como recibo.
10. **Observabilidad:** logs estructurados, tiempos por fase, costes/cuotas cuando estén disponibles y métricas de calidad.
11. **Pruebas de integración:** verificar los comandos y respuestas reales de Orca 1.4.319 en el entorno del operador.
12. **Seguridad:** validar permisos, secretos, setup hooks, ejecución de scripts y aislamiento.

No se debe interpretar la presencia de un script inicial como prueba de que todo el flujo está implementado. El POC debe avanzar por hitos verificables.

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
- **Notificación:** proveedor global `NOTIFICATION_PROVIDER=teams|google_chat`; si se omite, se infiere cuando solo hay un webhook configurado.
- **Alcance de la ejecución:** el worker se lanza con el worktree del working folder objetivo (`--worktree path:<working-folder>`); las instrucciones de rol, snapshots y directorio de salida se pasan por ruta absoluta, porque el worktree no contiene `factory-spec/`.

No copies `factory-spec/` ni `adapters/` en el repositorio objetivo.

### 14.3 Preparar `config/factory.env`

```bash
cp config/factory.env.example config/factory.env
```

Editar los valores necesarios. El fichero real `config/factory.env` está en `.gitignore` y no debe commitearse. Los scripts `factory-start` y `start-spec-validator` lo cargan (se puede cambiar la ruta con `FACTORY_ENV_FILE`); las variables ya presentes en el entorno tienen prioridad sobre el fichero. El cargador no ejecuta el fichero, solo lee pares `KEY=VALUE`.

Variables globales principales:

| Variable | Uso |
|---|---|
| `GITHUB_TOKEN` | Credencial de servicio de la fábrica para GitHub (SCM y GitHub Issues) |
| `GITHUB_HOST`, `GITHUB_API_URL` | Host GitHub (`github.com` por defecto) y endpoint API (`https://api.github.com` por defecto; cambiar para GitHub Enterprise) |
| `GITLAB_TOKEN`, `GITLAB_BASE_URL` | Credencial de servicio de GitLab y URL base de la instancia GitLab |
| `JIRA_BASE_URL`, `JIRA_TOKEN` | Instancia Jira global y credencial de servicio |
| `JIRA_EMAIL` | Opcional: si está definido se usa Basic auth (`email:token`, típico de Jira Cloud); si no, Bearer (PAT en Jira Server/Data Center) |
| `NOTIFICATION_PROVIDER` | `teams` o `google_chat` |
| `TEAMS_WEBHOOK_URL`, `GOOGLE_CHAT_WEBHOOK_URL` | Webhooks de notificación (el del proveedor seleccionado) |
| `DEFAULT_BASE_BRANCH` | Rama base por defecto |
| `FACTORY_MAX_PHASE_ATTEMPTS`, `FACTORY_MAX_REVIEW_CYCLES` | Límites operativos |

El modelo del worker de validación se elige con la variable de entorno `FACTORY_SPEC_VALIDATOR_MODEL`. Revisar `factory-spec/models.yaml` y comprobar que los IDs gratuitos siguen apareciendo en `opencode models` en el host donde se lanzarán los workers.

### 14.4 Ejecutar comprobaciones

```bash
./scripts/preflight.sh
```

### 14.5 Crear el Run inicial

Desde el directorio del repositorio de la fábrica, por ejemplo para `simple-pos`:

```bash
./adapters/orca/bin/factory-start \
  --workdir ~/workspace/simple-pos \
  --issue 1 \
  --objective "Implementar la issue 1 y preparar un Merge Request"
```

- `--workdir` (alias `--repo`) es la carpeta de trabajo del repositorio objetivo; su `origin` determina GitHub/GitLab y el repositorio.
- `--issue 1` (o `#1`) busca la issue 1 en GitHub Issues del repositorio del `origin`. Para Jira usar `--issue PROJ-123`. `--tracker jira|github` fuerza el tracker.
- El SDD se busca por convención en el working folder; para `simple-pos` la issue 1 encontraría `docs/specs/001-promo-codes.md`. Si está en otra ruta, pasar `--sdd /ruta/al/spec.md`.

El script valida la configuración global y el repositorio, resuelve el `origin`, descarga la issue con `scripts/fetch_issue.py`, localiza y copia el SDD, y guarda snapshots normalizados y hashes en `.factory/runs/<repo-id>/<issue>/inputs/` (`issue.json`, `issue.md`, `sdd.md`). Después crea el Run y la Task de validación con rutas absolutas a instrucciones, snapshots y directorio de salida y **lanza el worker de validación** con `opencode2` sobre el worktree del working folder. Guarda recibos y `run.json` en la fábrica y se niega a crear un Run duplicado si ya existe `run.json` para ese repositorio e issue. Es, por tanto, el único comando necesario para arrancar la fase de validación.

Con `--no-worker` se preparan solo snapshots, Run y Task sin lanzar el worker; el lanzamiento se puede hacer después con `start-spec-validator`.

### 14.6 Reintentar el worker de validación

Normalmente no hace falta ejecutar este paso: `factory-start` ya lanza el worker. `start-spec-validator` sirve para reintentar el lanzamiento si falló (por ejemplo, porque Orca no estaba disponible) o si se usó `--no-worker`; localiza el mismo Run por working folder + issue y no duplica nada:

```bash
./adapters/orca/bin/start-spec-validator \
  --workdir ~/workspace/simple-pos \
  --issue 1
```

El worker usa `opencode2`, el worktree del working folder objetivo y el modelo gratuito configurado por defecto en el script. Se puede cambiar mediante:

```bash
FACTORY_SPEC_VALIDATOR_MODEL=opencode/deepseek-v4.1-flash-free \
  ./adapters/orca/bin/start-spec-validator \
    --workdir ~/workspace/simple-pos --issue 1
```

El worker recibe la ruta absoluta de `factory-spec/agents/spec-validator.md`, de los snapshots y del directorio de salida; debe escribir `validation_report.json` y `questions.md` en `.factory/runs/<repo-id>/<issue>/outputs/` y no en el repositorio objetivo.

Inspecciona el resultado con los comandos de orchestration de Orca (`worker-list`, `worker-show`, `worker-read`, `task-list`, `inbox`), siguiendo la ayuda de tu versión.

### 14.7 Enviar una notificación (adaptador de canal)

El adaptador `scripts/notify.py` usa el proveedor global configurado (`teams` o `google_chat`):

```bash
python3 scripts/notify.py \
  --env-file config/factory.env \
  --title "Issue lista para revisión" \
  --text "El MR está preparado: https://..." \
  --output .factory/runs/<repo-id>/<issue>/outputs/notification.json
```

El recibo JSON incluye proveedor, estado HTTP, timestamp y hash del payload, sin exponer el webhook ni tokens.

### 14.8 Limitaciones actuales del starter

- Solo está automatizada la primera fase (validación de especificación): un solo comando (`factory-start`) prepara snapshots, Run, Task y lanza el worker de validación. El coordinador que encadena y reanuda el resto de fases (viabilidad, planificación, implementación, tests, revisión, MR/PR y notificación) sigue pendiente (ver sección 13); `start-spec-validator` existe solo como reintento del lanzamiento de esa primera fase.
- La descarga de issue y SDD funciona para Jira REST API v2 y GitHub Issues API con un caso básico (descripción, comentarios, etiquetas, enlaces); faltan validaciones en entornos reales (rate limits, paginación completa de Jira, adjuntos, autenticación corporativa).
- El worker se lanza sobre el checkout del repositorio objetivo; los worktrees dedicados para implementación y el publisher (MR GitLab / PR GitHub) aún no están implementados.
- La integración del notifier en el flujo orquestado está pendiente; el adaptador `scripts/notify.py` ya está disponible.
- La configuración es global por diseño (no por proyecto); cambiar `factory.env` afecta a todos los repositorios.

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

### Hito 1 — POC de orquestación local
Demostrar Run, Tasks, worker OpenCode, validación SDD y lectura de resultados en Orca.

### Hito 2 — Human-in-the-loop
Demostrar preguntas, decision gates, respuestas y reanudación sin perder contexto.

### Hito 3 — Flujo de ingeniería
Añadir viabilidad, planificación, aprobación, worktrees, implementación y tests.

### Hito 4 — Revisión de calidad
Añadir reviewer separado, trazabilidad de requisitos, findings y ciclos de corrección limitados.

### Hito 5 — Integraciones
Conectar Jira/GitHub Issues, GitLab/GitHub y Teams/Google Chat con credenciales de mínimo privilegio e idempotencia.

### Hito 6 — Endurecimiento
Añadir recuperación tras reinicios, observabilidad, métricas, controles de seguridad y pruebas de fallos.

### Hito 7 — Portabilidad
Implementar un segundo runtime adapter para demostrar que el Factory Core puede reutilizarse sin cambiar SDD, agentes, contratos ni workflow lógico.

---

## 17. Principio rector

La fábrica no debe limitarse a encadenar prompts ni a confiar en que un agente diga que ha terminado. Debe comportarse como un proceso de ingeniería: requisitos trazables, decisiones explícitas, aislamiento, evidencias, pruebas, revisión independiente y aprobación humana en los puntos adecuados.

**El objetivo no es que la IA produzca código lo más rápido posible; es que entregue un cambio verificable, comprensible y revisable, con un nivel de control compatible con el desarrollo profesional de software.**
