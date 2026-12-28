# AI Software Factory — Orca POC

> **Propósito:** convertir una issue de Jira y su especificación SDD en un Merge Request de GitLab implementado, probado y revisado por agentes de IA, con intervención humana cuando sea necesaria y notificación final en Microsoft Teams.

Este documento explica el problema que resuelve el proyecto, la arquitectura, el flujo funcional, las decisiones de diseño, las responsabilidades de los agentes, la configuración actual y el camino previsto para evolucionar el POC hacia una solución más completa.

---

## 1. Resumen ejecutivo

La AI Software Factory automatiza de forma controlada el ciclo que va desde una petición de cambio de software hasta una propuesta de código lista para revisión humana.

La entrada es una issue de Jira que debe enlazar con una especificación **SDD (Software Design Description)** en Markdown. La fábrica comprueba primero que la petición esté suficientemente definida; después analiza si el cambio es viable en el repositorio existente, prepara un plan técnico, solicita aprobación humana, implementa el cambio en un entorno aislado, ejecuta pruebas y somete el resultado a una revisión independiente. Si todas las puertas de calidad se superan, prepara un Merge Request en GitLab y avisa por Microsoft Teams.

La solución se construye inicialmente sobre **Orca IDE como motor de orquestación** y **OpenCode como CLI de agentes**. Esta elección permite obtener un POC rápido aprovechando capacidades existentes de Orca: Runs, Tasks, workers supervisados, dependencias, worktrees, mensajería y decision gates.

**Orca no debe convertirse en una dependencia del núcleo funcional.** La definición del proceso, las instrucciones de los agentes, los contratos, el SDD, las políticas y los criterios de calidad se mantienen independientes del runtime. La integración específica de Orca vive en `adapters/orca/`. En el futuro se podrá sustituir Orca por otro motor sin tener que rediseñar la fábrica completa.

Este repositorio es un **starter POC**: contiene la estructura, los contratos iniciales, instrucciones, políticas y scripts de arranque. No debe confundirse con una integración de producción ya terminada. Los conectores reales de Jira, GitLab y Teams, así como el coordinador que ejecuta y reanuda todas las fases, deben completarse y probarse en el entorno objetivo.

## 2. Objetivos

### 2.1 Objetivo principal

A partir de una issue Jira bien definida y su SDD:

1. Validar que la petición es correcta, completa, coherente y verificable.
2. Evaluar la viabilidad del cambio sobre el código existente.
3. Diseñar un plan técnico y resolver las dudas con el developer.
4. Implementar el cambio usando agentes, skills, subagentes y worktrees cuando aporten valor.
5. Ejecutar las pruebas relevantes.
6. Revisar de forma independiente la arquitectura, la calidad y el cumplimiento de la petición original.
7. Crear un Merge Request claro y trazable en GitLab.
8. Notificar en Microsoft Teams que el MR está listo para revisión.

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
    A["Jira issue + SDD Markdown"] --> B["1. Validación de especificación"]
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
    I -->|APPROVED| J["7. Aprobación y creación de MR"]
    J --> K["8. Notificación Teams"]
    K --> L["COMPLETED"]
```

### Fase 1 — Validación de Jira y SDD

El validador comprueba que la petición contiene información suficiente para que un equipo de ingeniería pueda implementarla sin tener que inventar requisitos.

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
- snapshot original de Jira;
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

### Fase 7 — Creación del Merge Request

Tras superar las puertas de calidad y recibir la aprobación requerida, el publisher crea el MR.

La descripción debe incluir:
- issue Jira y enlace;
- revisión/commit del SDD;
- requisitos y criterios de aceptación cubiertos;
- resumen de los cambios y componentes afectados;
- tests ejecutados y resultados;
- resultado de la revisión independiente;
- riesgos, limitaciones y notas de migración/rollback;
- estimación orientativa del tiempo de revisión humana.

La estimación de revisión no es una medición objetiva. Debe ser un rango razonado según tamaño del diff, complejidad, riesgo y número de componentes afectados.

Antes de crear el MR, se comprueba si ya existe uno para esa issue/rama para evitar duplicados.

### Fase 8 — Notificación en Microsoft Teams

Cuando el MR está creado, se envía una notificación al destino configurado con:
- clave de Jira;
- título y URL del MR;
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
Jira ──┐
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
       v
 GitLab MR ──> Microsoft Teams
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

El YAML `factory-spec/workflows/jira-to-mr.yaml` es un contrato declarativo propio de este proyecto. **No es un fichero de workflow nativo que Orca importe o ejecute automáticamente.** El coordinador/adaptador debe interpretarlo y ejecutar las operaciones correspondientes.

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
| `spec-validator` | Validar Jira y SDD |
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

Cada issue debe tener un SDD Markdown propio, por ejemplo:

```text
specs/
  PROJ-123/
    spec.md
```

El SDD define el problema, el comportamiento esperado, requisitos, criterios de aceptación, restricciones y pruebas. Jira debe enlazarlo.

La plantilla está en `factory-spec/sdd/spec-template.md`.

Principios:
- el SDD aprobado es la fuente de verdad funcional;
- el plan técnico deriva del SDD, no lo sustituye;
- requisitos y criterios de aceptación tienen IDs estables;
- se permite `N/A` justificado para secciones irrelevantes;
- no se implementa con preguntas bloqueantes abiertas;
- al iniciar un Run se conserva un snapshot inmutable de Jira y SDD;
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
- snapshots de Jira y SDD;
- hash/revisión de la especificación;
- preguntas y respuestas humanas;
- informe de viabilidad;
- plan y aprobación;
- commits y diff;
- logs y resultados de tests;
- findings y decisión de revisión;
- URL/ID del MR;
- recibo de Teams;
- estado, intentos, timestamps y errores de cada fase.

La recuperación debe ser idempotente:
- no crear dos Runs para el mismo intento lógico;
- no crear Tasks o workers duplicados por una respuesta perdida;
- no publicar MRs duplicados;
- no repetir una mutación cuyo resultado es desconocido sin inspeccionarla;
- utilizar los mecanismos de recuperación de Orca y los identificadores de operación cuando corresponda.

El estado y los artefactos deben sobrevivir a reinicios del coordinador. La ubicación `.factory/runs/` es el punto inicial del POC; antes de producción se debe decidir su retención, backup y control de acceso.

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
- credenciales separadas y de privilegio mínimo para Jira, GitLab y Teams;
- worktrees aislados para cambios;
- scripts permitidos mediante allowlist y revisados;
- revisión de hooks de setup del repositorio antes de permitir su ejecución;
- no dar acceso de escritura o publicación a agentes que no lo necesitan;
- aprobación humana antes de publicar el MR en el POC;
- registrar acciones relevantes sin volcar tokens ni datos sensibles;
- considerar Jira, documentación, ficheros del repositorio y respuestas de agentes como entradas no confiables;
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
│   │   └── jira-to-mr.yaml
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
│   └── preflight.sh
├── examples/
│   └── sample-jira-123/
│       └── spec.md
└── .factory/
    └── runs/
```

## 13. Estado actual del POC

### Incluido en este repositorio

- definición inicial del flujo Jira → MR;
- plantilla y reglas SDD;
- instrucciones iniciales de agentes;
- contratos JSON Schema;
- políticas iniciales de retries, timeouts y quality gates;
- configuración provisional de modelos gratuitos OpenCode;
- documentación del adaptador Orca;
- script de preflight;
- script inicial para crear Run y Task de validación;
- script para iniciar el worker de validación;
- ejemplo de SDD.

### Pendiente de implementar o validar

1. **Coordinador real:** interpretar el workflow, gestionar estados, crear Tasks y dependencias, iniciar workers, validar artefactos y avanzar fases.
2. **Reanudación completa:** recuperar Runs, gates, preguntas y workers después de reinicios.
3. **Jira connector:** obtener issue, comentarios, adjuntos y enlace al SDD; guardar snapshot.
4. **Gestión de SDD:** localizar la especificación, validar su revisión y detectar cambios.
5. **Git integration:** crear worktrees/ramas, recoger diff, commits y estado del repositorio.
6. **Testing runner:** ejecutar comandos del proyecto con allowlist y conservar resultados.
7. **Reviewer loop:** devolver findings a implementación con un límite de ciclos.
8. **GitLab publisher:** crear MR idempotente y generar la descripción completa.
9. **Teams notifier:** enviar notificación y registrar recibo.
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
- `git`, `jq` y `python3`;
- un repositorio de aplicación accesible;
- un SDD de prueba.

Comprobar:

```bash
orca-ide --version
orca-ide agent installed
orca-ide orchestration --help
opencode --version
opencode models
git --version
jq --version
```

La orquestación de Orca puede requerir que la funcionalidad experimental correspondiente esté habilitada en la configuración de Orca.

### 14.2 Preparar configuración

```bash
cp config/factory.env.example config/factory.env
```

Editar los valores necesarios. No añadir el fichero real `factory.env` al repositorio.

Revisar `factory-spec/models.yaml` y comprobar que los IDs gratuitos siguen apareciendo en `opencode models` en el host donde se lanzarán los workers.

### 14.3 Ejecutar comprobaciones

```bash
./scripts/preflight.sh
```

### 14.4 Crear el Run inicial

Desde el directorio del repositorio de la fábrica:

```bash
./adapters/orca/bin/factory-start \
  --issue PROJ-123 \
  --repo /ruta/al/repositorio-de-la-aplicacion \
  --objective "Implementar PROJ-123 y preparar un Merge Request"
```

El script crea el Run y la primera Task. Guarda recibos y metadatos bajo `.factory/runs/PROJ-123/`.

**Importante:** el script no descarga automáticamente la issue de Jira ni copia el SDD al workspace. Para esta primera prueba, prepara manualmente esos artefactos en el repositorio/workspace y asegúrate de que el worker puede leerlos.

### 14.5 Iniciar el worker de validación

```bash
./adapters/orca/bin/start-spec-validator PROJ-123
```

El worker se lanza con `opencode2` y el modelo gratuito configurado por defecto en el script. Se puede cambiar mediante:

```bash
FACTORY_SPEC_VALIDATOR_MODEL=opencode/deepseek-v4.1-flash-free \
  ./adapters/orca/bin/start-spec-validator PROJ-123
```

Inspecciona el resultado con los comandos de orchestration de Orca (`worker-list`, `worker-show`, `worker-read`, `task-list`, `inbox`), siguiendo la ayuda de tu versión.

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
Conectar Jira, GitLab y Teams con credenciales de mínimo privilegio e idempotencia.

### Hito 6 — Endurecimiento
Añadir recuperación tras reinicios, observabilidad, métricas, controles de seguridad y pruebas de fallos.

### Hito 7 — Portabilidad
Implementar un segundo runtime adapter para demostrar que el Factory Core puede reutilizarse sin cambiar SDD, agentes, contratos ni workflow lógico.

---

## 17. Principio rector

La fábrica no debe limitarse a encadenar prompts ni a confiar en que un agente diga que ha terminado. Debe comportarse como un proceso de ingeniería: requisitos trazables, decisiones explícitas, aislamiento, evidencias, pruebas, revisión independiente y aprobación humana en los puntos adecuados.

**El objetivo no es que la IA produzca código lo más rápido posible; es que entregue un cambio verificable, comprensible y revisable, con un nivel de control compatible con el desarrollo profesional de software.**
