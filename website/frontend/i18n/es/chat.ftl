# Translation of en/chat.ftl. Change it together with the English catalog.

chat-activity-the-bot-is-working = El bot está trabajando...
chat-composer-ask-the-bot = Pregunta al bot...
chat-composer-internet-tools = Herramientas de internet
chat-composer-agent-language-title = El agente responde en { $language }. Cambia el idioma en los ajustes, en una pestaña nueva.
chat-composer-try-again-in-s = Inténtalo de nuevo en { $secs } s
chat-composer-stop-the-answer-the-partial = Detener la respuesta (la parte ya escrita no se guarda en la conversación)
chat-composer-starting-the-conversation-u = Iniciando la conversación…
chat-composer-send = Enviar
chat-reference-remove = Quitar el enlace
chat-reference-kind-search = Búsqueda
chat-reference-kind-document = Documento
chat-reference-kind-storage = Explorador de archivos
chat-reference-kind-collection = Colección
chat-reference-kind-folder = Carpeta
chat-reference-kind-email-graph = Gráfico de correo
chat-reference-kind-chat = Chat
chat-reference-kind-board = Tablero
chat-reference-kind-manual = Sección del manual
chat-item-citation-loading = Cargando…
chat-item-citation-chat-unavailable = Este chat se eliminó, o no eres miembro de su grupo.
chat-item-citation-board-unavailable = Este tablero se eliminó, o no eres miembro de su grupo.
chat-conversation-find-search-in-conversation = Buscar en la conversación
chat-conversation-find-previous-match = Coincidencia anterior
chat-conversation-find-next-match = Coincidencia siguiente
chat-conversation-find-investigation-board = Tablero de investigación
doc-ref-card-not-openable = No se puede abrir: { $reason }.
doc-ref-card-the-search-term-was = El término de búsqueda fue{" "}
doc-ref-card-open = Abrir
doc-ref-card-not-openable-2 = No se puede abrir
chat-markdown-text-show-the-cited-source = Mostrar la fuente citada
chat-markdown-text-no-citation-of-this-conversation = Ninguna cita de esta conversación dio este identificador, así que ningún documento lo respalda.
chat-markdown-text-citations-of-this-conversation-gave = Las citas de esta conversación dieron este identificador a más de un documento, así que no enlaza con ninguno.
cards-browser-card-open-the-archived-page = Abrir la página archivada
cards-browser-card-the-page-itself-was-not = La propia página no se archivó (estado: { $artifact_status }). La captura de pantalla de arriba es lo que se conservó.
cards-browser-card-click-the-screenshot-to-open = Haz clic en la captura de pantalla para abrir la página archivada.
cards-browser-card-show-less = Mostrar menos
cards-browser-card-show-all = Mostrar todo
cards-browser-card-archived-page = Página archivada
cards-browser-card-download = Descargar
cards-browser-card-archived-copy-of = Copia archivada de { $artifact_url }
cards-browser-card-this-page-was-not-archived = Esta página no se archivó (estado: { $artifact_status }).
cards-entities-card-with-a-card = { $openable } con ficha
cards-entities-card-the-entity-list-was-cut = La lista de entidades se recortó.
cards-entities-card-open-the-card-for-this = Abrir la ficha de este valor ({ $rule_id })
cards-entities-card-no-card-this-conversation-never = Sin ficha: esta conversación nunca nombró el conjunto de datos del que proceden estos valores, y el visor se dirige por conjunto de datos.
cards-entities-card-more-all-of-them-in = { $rest } más, todas en el panel de entidades del documento.{" "}
cards-entities-card-names-organisations-and-places-above = Los nombres, las organizaciones y los lugares de arriba son una lectura que un modelo hizo de la prosa. Ninguna regla los validó, así que no hay nada que explicar y no abren nada.
cards-entities-card-nothing-extracted-from-this-document = No se extrajo nada de este documento.
chat-tool-cards-hide = Ocultar
chat-tool-cards-expand = Expandir
chat-tool-cards-hide-raw-json = Ocultar el JSON sin procesar
chat-tool-cards-show-raw-json = Mostrar el JSON sin procesar
cards-result-cards-search-this = Buscar esto
cards-result-cards-search-every-collection = Buscar en todas las colecciones
cards-result-cards-form = Variante { $index }: { $form }
cards-result-cards-show-full-text = Mostrar el texto completo
cards-result-cards-quote = Cita textual: { $quote }
cards-result-cards-reason = Motivo: { $why }
cards-result-cards-open-question = Pregunta abierta: { $question }
cards-result-cards-the-explore-gave-this-answer = La exploración dio esta respuesta a su tablero como un hallazgo { $kind ->
        [sourced] con fuentes
        [inferred] inferido
        [not_found] de «no encontrado»
       *[other] de tipo desconocido
    }.
cards-result-cards-it-left-no-open-question = No dejó ninguna pregunta abierta.
cards-result-cards-open-questions-for-the-board = Preguntas abiertas para el tablero:
cards-result-cards-arguments = Argumentos
cards-result-cards-list-after-the-call = Lista tras la llamada: { $snapshot_goal }
cards-result-cards-replaces = {" "}· sustituye a { $replaces_id }
cards-result-cards-the-list-at-this-version = La lista de esta versión no está almacenada.
web-search-card-these-sources-returned-nothing-so = Estas fuentes no devolvieron nada, así que los resultados proceden de menos fuentes de las previstas
web-search-card-u-degraded = ⚠ { $degraded_len } degradadas
web-search-card-form = Variante { $index }: { $form }
web-search-card-no-results-from = Sin resultados de: { $degraded_text }
web-search-card-no-results-every-source-answered = Sin resultados. Todas las fuentes respondieron y ninguna tenía nada para esta consulta.
web-search-card-the-lowest-ranked-results-were = Se descartaron los resultados peor clasificados para que esta llamada quepa en la transcripción. El asistente los vio todos.
web-search-card-view-search-details = Ver los detalles de la búsqueda.
web-search-card-the-stored-result-could-not = el resultado almacenado no se pudo leer de nuevo como JSON
web-search-card-nothing-was-stored-for-this = No se almacenó nada para esta llamada.
web-search-card-forms = Variantes: { $forms }
web-search-card-kind = Tipo: { $row_kind }
web-search-card-published = Publicado: { $row_published }
web-search-card-loading-search-detail-u = Cargando los detalles de la búsqueda…
web-search-card-could-not-load-the-search = No se pudieron cargar los detalles de la búsqueda: { $e }
web-search-card-malformed-detail = Detalle mal formado: { $e }
web-search-card-the-tool-returned-selected-results = La herramienta devolvió al modelo los resultados seleccionados.
web-search-card-results-use-reciprocal-rank-fusion = Los resultados usan fusión de rangos recíprocos.
web-search-card-returned-nothing = no devolvió nada: { $degraded }
web-search-card-all-candidates-use-fusion-order = Todos los candidatos usan el orden de fusión.
web-search-card-the-cross-encoder-ranks-selected = El cross-encoder clasifica los resultados seleccionados.
web-search-card-selected-results-use-fusion-order = Los resultados seleccionados usan el orden de fusión.
web-search-card-search-detail = Detalles de la búsqueda
web-search-card-rrf = RRF #{ $row_rrf_rank }
chat-tool-disclosure-search-this = Buscar esto
chat-tool-disclosure-search-every-collection = Buscar en todas las colecciones
chat-tool-disclosure-hide = Ocultar
chat-tool-disclosure-expand = Expandir
chat-tool-disclosure-this-step-was-recorded-before = Este paso se registró antes de que se almacenaran los argumentos y los resultados de las herramientas. Solo está disponible el resumen de abajo.
chat-tool-disclosure-arguments = Argumentos
chat-tool-disclosure-result = Resultado
chat-tool-disclosure-hide-raw-json = Ocultar el JSON sin procesar
chat-tool-disclosure-show-raw-json = Mostrar el JSON sin procesar
chat-tool-disclosure-input-json = JSON de entrada
chat-tool-disclosure-output-json = JSON de salida
chat-transcript-ask-a-question-about-the = Haz una pregunta sobre los documentos de tus colecciones.
chat-transcript-suggested-next = Siguientes sugerencias...
chat-transcript-earlier-answer = Respuesta anterior
chat-transcript-tokens-the-conversation-carries-the = Tokens que arrastra la conversación, el mayor contexto individual que se facturó en este turno y cuánto de la ventana del modelo usó
chat-transcript-instruction-to-the-agent = Instrucción al agente
chat-transcript-the-context-stays-above-the = {" "}El contexto sigue por encima del objetivo de { $target }.
chat-transcript-summary-parts-failed-the-record = {" "}Fallaron { $failed } partes del resumen. El registro contiene solo las listas.
chat-transcript-show-the-record = Mostrar el registro
chat-transcript-hide-reasoning = Ocultar el razonamiento
chat-transcript-show-reasoning = Mostrar el razonamiento
chat-transcript-from-u-hide = { $count } { $count ->
        [one] documento
       *[other] documentos
    } de { $tool } — ocultar
chat-transcript-from-u-show = { $count } { $count ->
        [one] documento
       *[other] documentos
    } de { $tool } — mostrar
chat-transcript-u-hide = { $summary } — ocultar
chat-transcript-u-show = { $summary } — mostrar
chat-transcript-citations-of-this-conversation-give = Las citas de esta conversación dan { $doc_handle } a más de un documento. La respuesta no lo enlaza con ninguno.
chat-transcript-report = Informe { $label }
chat-transcript-open-in-the-workspace = Abrir en el espacio de trabajo
chat-transcript-this-version-could-not-be = Esta versión no se pudo leer. A continuación va el texto de chat de la respuesta.
chat-transcript-files = Archivos
chat-transcript-version = { $file_name }, versión { $file_version }
chat-web-find-exact-text = Buscar texto exacto
chat-web-previous-match = Coincidencia anterior
chat-web-next-match = Coincidencia siguiente
chat-web-close-preview = Cerrar la vista previa
chat-web-the-captured-page-could-not = No se pudo cargar la página capturada.
chat-web-loading = Cargando…
chat-workspace-pane-workspace = Espacio de trabajo
chat-workspace-pane-close-the-workspace = Cerrar el espacio de trabajo
chat-workspace-pane-close = Cerrar
chat-workspace-pane-loading-the-files-u = Cargando los archivos…
chat-workspace-pane-the-files-could-not-be = No se pudieron cargar los archivos: { $error }
chat-workspace-pane-this-conversation-has-no-files = Esta conversación no tiene archivos.
chat-workspace-pane-version = versión { $entry_version }, { $length_text_entry_chars }
chat-workspace-pane-choose-a-file-to-read = Elige un archivo para leerlo.
chat-workspace-pane-loading-the-file-u = Cargando el archivo…
chat-workspace-pane-the-file-could-not-be = No se pudo cargar el archivo: { $error }
chat-workspace-pane-version-2 = { $found_name }, versión { $found_version }
chat-board-create-collections = Colecciones
chat-board-create-loading-collections-u = Cargando colecciones…
chat-board-create-hoover-search-new-board = Búsqueda Hoover - Tablero nuevo
chat-board-create-ai-chat = Chat de IA
chat-board-create-new-investigation-board = Tablero de investigación nuevo
chat-board-create-a-board-runs-its-goals = Un tablero ejecuta sus objetivos como una secuencia de exploraciones del agente. Cada exploración es un chat que termina en un hallazgo del tablero. Tú revisas la respuesta de cada objetivo, y puedes rechazar hallazgos y añadir pistas mientras se ejecuta.
chat-board-create-title = Título
chat-board-create-goal = Objetivo
chat-board-create-remove-this-goal = Quitar este objetivo
chat-board-create-remove = Quitar
chat-board-create-add-a-goal = Añadir un objetivo
chat-board-create-hint-optional = Pista (opcional)
chat-board-create-hint-n-optional = Pista { $index_1 }
chat-board-create-remove-this-hint = Quitar esta pista
chat-board-create-add-hint = Añadir pista
chat-board-create-context-optional = Contexto (opcional)
chat-board-create-sources = Fuentes
chat-board-create-internet-tools = Herramientas de internet
chat-board-create-creating-board = Creando el tablero...
chat-board-create-create-board = Crear tablero
chat-board-create-board-language = Idioma del tablero
ai-chat-board-hoover-search-board = Búsqueda Hoover - Tablero
ai-chat-board-loading-the-board-u = Cargando el tablero…
ai-chat-board-show-the-board-overview = Mostrar la vista general del tablero
ai-chat-board-zoom-out = Alejar
ai-chat-board-zoom-in = Acercar
ai-chat-board-u-ai-chat = ← Chat de IA
ai-chat-board-settings = Ajustes
ai-chat-board-board-settings = Ajustes del tablero
ai-chat-board-internet-tools = Herramientas de internet
ai-chat-board-the-next-explores-of-the = Las próximas exploraciones del tablero pueden buscar en la web y leer páginas web. Las exploraciones en curso conservan el ajuste con el que empezaron.
ai-chat-board-collections = Colecciones
ai-chat-board-the-collections-are-fixed-when = Las colecciones se fijan cuando se crea el tablero.
ai-chat-board-language = Idioma
ai-chat-board-the-language-is-fixed-when = El idioma se fija cuando se crea el tablero.
ai-chat-board-the-agent-language-of-the-owner = El idioma del agente del propietario
ai-chat-board-confirm-drop = Confirmar el descarte
ai-chat-board-drop-the-board = Descartar el tablero
ai-chat-board-close = Cerrar
ai-chat-board-the-board-used-its-explore = El tablero usó su límite de exploraciones
ai-chat-board-the-board-used-explores-the = El tablero usó { $explore_limit } exploraciones, el límite de un tablero. No inicia más trabajo. Aún puedes decidir sobre las respuestas propuestas.
ai-chat-board-create-a-new-board-to = Crea un tablero nuevo para continuar la investigación
ai-chat-board-goal = Objetivo
ai-chat-board-goals = Objetivos
ai-chat-board-add-new-goal = Añadir un objetivo nuevo...
ai-chat-board-a-new-goal = Un objetivo nuevo
ai-chat-board-add-goal = Añadir objetivo
ai-chat-board-a-board-has-at-most = Un tablero tiene como máximo { $max_goals } objetivos. Crea un tablero nuevo para otro objetivo.
ai-chat-board-background-context = Contexto de partida
ai-chat-board-continue-with-a-correction = Continuar con una corrección
ai-chat-board-correction-what-is-wrong-or = Corrección: qué es incorrecto o qué falta. El tablero continúa con ella.
ai-chat-board-the-board-waits-for-your = El tablero espera tu revisión
ai-chat-board-the-board-used-its-budget = El tablero usó su presupuesto de { $snap_max_explores } exploraciones.
ai-chat-board-the-assessments-gave-no-usable = Las evaluaciones no dieron ninguna dirección utilizable.
ai-chat-board-accept-or-reject-the-proposed = Acepta o rechaza la respuesta propuesta de cada objetivo de arriba. Una respuesta rechazada permite que el tablero continúe de inmediato.
ai-chat-board-no-proposed-answer-waits-for = Ninguna respuesta propuesta espera tu decisión.
ai-chat-board-reopen-the-board-to-continue = Reabre el tablero para continuar los objetivos abiertos. Conserva sus hallazgos y respuestas.
ai-chat-board-close-the-board-to-accept = Cierra el tablero para aceptar todas las respuestas propuestas y detenerlo, o continúalo con una corrección.
ai-chat-board-close-the-board = Cerrar el tablero
ai-chat-board-or-reopen-the-board-to = O reabre el tablero para continuar los objetivos abiertos sin una corrección.
ai-chat-board-the-board-is-complete = El tablero está completo
ai-chat-board-a-goal-has-no-accepted = Un objetivo no tiene una respuesta aceptada. Reabre el tablero para continuarlo. El tablero conserva sus hallazgos y respuestas.
ai-chat-board-add-a-hint = Añadir una pista
ai-chat-board-the-next-assessment-reads-every = La próxima evaluación lee todas las pistas. Una pista también responde a una exploración que hizo una pregunta.
ai-chat-board-add-hint = Añadir pista
ai-chat-board-events = Eventos
ai-chat-board-newest-first = Más recientes primero
ai-chat-board-date = Fecha
ai-chat-board-actor = Actor
ai-chat-board-event = Evento
ai-chat-board-show-details = Mostrar detalles
ai-chat-board-open = Abrir
ai-chat-board-show-the-newest-events = Mostrar los { $event_rows } eventos más recientes
ai-chat-board-show-all-events = Mostrar los { $snap_events_len } eventos
ai-chat-board-statistics = Estadísticas
ai-chat-board-explores = Exploraciones
ai-chat-board-model-steps-per-explore = Pasos del modelo por exploración
ai-chat-board-assessments = Evaluaciones
ai-chat-board-intents = Intenciones
ai-chat-board-findings = Hallazgos
ai-chat-board-created = Creado
ai-chat-board-rejected-this-finding-on-the = { $rejected_by } rechazó este hallazgo el { $format_utc_ms_fact_rejected_ms }. El tablero ya no lo usa.
ai-chat-board-this-finding-was-replaced-by = Este hallazgo se sustituyó por { $new } el { $date }. El tablero ya no lo usa.
ai-chat-board-rejected-this-finding-the-board = { $rejected_by } rechazó este hallazgo. El tablero ya no lo usa.
ai-chat-board-no-reason-was-given = No se indicó ningún motivo.
ai-chat-board-reason = Motivo: { $fact_rejected_reason }
ai-chat-board-open-questions = Preguntas abiertas
ai-chat-board-explored-in = Explorada en{" "}
ai-chat-board-explore-this-question = Explorar esta pregunta
ai-chat-board-your-questions = Tus preguntas
ai-chat-board-ask-about-the-background-context = Preguntar sobre el contexto de partida
ai-chat-board-ask-about-this-finding = Preguntar sobre este hallazgo
ai-chat-board-a-follow-up-question-about = Una pregunta de seguimiento sobre este nodo
ai-chat-board-ask = Preguntar
ai-chat-board-checks-that-changed-this-finding = Comprobaciones que modificaron este hallazgo
ai-chat-board-reject-this-correction = Rechazar esta corrección
ai-chat-board-reject-this-finding = Rechazar este hallazgo
ai-chat-board-not-answered-the-board-was = Sin respuesta. El tablero se finalizó sin una respuesta para este objetivo. Una pista o una reapertura lo abre de nuevo.
ai-chat-board-no-answer-yet = Aún no hay respuesta.
ai-chat-board-the-findings-of-this-answer = Los hallazgos de esta respuesta son búsquedas que no encontraron nada. Acéptala para registrar que los documentos no responden al objetivo, o recházala para continuar la investigación.
ai-chat-board-open-an-assessment-to-read = {"."} Abre una evaluación para leer el motivo.
ai-chat-board-from-the-findings = De los hallazgos{" "}
ai-chat-board-accept-answer = Aceptar la respuesta
ai-chat-board-why-the-answer-is-wrong = Por qué la respuesta es incorrecta o incompleta
ai-chat-board-reject-answer = Rechazar la respuesta
ai-chat-board-intent = Intención
ai-chat-board-attempts-declared = Intentos: { $intent_attempts }. Declarada { $format_utc_ms_intent_created_ms }.
ai-chat-board-the-explore-asked = La exploración preguntó
ai-chat-board-add-a-hint-in-the = Añade una pista en la vista general del tablero para responderla.
ai-chat-board-last-error = Último error
ai-chat-board-brief = Encargo
ai-chat-board-open-the-explore-chat = Abrir el chat de la exploración
ai-chat-board-loading-the-assessment-u = Cargando la evaluación…
ai-chat-board-assessment = Evaluación { $reason_no }
ai-chat-board-model-outcome-ms = { $format_utc_ms_a_created_ms }. Modelo { $a_model }. Resultado { $a_outcome }. { $a_latency_ms } ms, { $tokens }.
ai-chat-board-checks-that-changed-it = Comprobaciones que lo modificaron
ai-chat-board-prompt = Prompt
ai-chat-board-this-assessment-ran-before-the = Esta evaluación se ejecutó antes de que se almacenaran los prompts.
ai-chat-board-response = Respuesta
ai-chat-history-hoover-search-chat-history = Búsqueda Hoover - Historial de chats
ai-chat-history-u-back = ← Volver
ai-chat-history-conversation-history = Historial de conversaciones
ai-chat-history-show-board-chats = Mostrar los chats de tableros
ai-chat-history-loading-u = Cargando…
ai-chat-history-could-not-load-history = No se pudo cargar el historial: { $e }
ai-chat-history-no-conversations-yet = Aún no hay conversaciones.
ai-chat-history-board = Tablero
ai-chat-history-new-chat = Chat nuevo
ai-chat-history-messages-updated = { $s_message_count ->
    [one] { $s_message_count } mensaje · actualizado { $s_updated_at }
    *[other] { $s_message_count } mensajes · actualizado { $s_updated_at }
    }

ai-chat-history-delete-conversation = Eliminar la conversación
ai-chat-history-delete = Eliminar
board-list-hoover-search-investigation-boards = Búsqueda Hoover - Tableros de investigación
item-list-search-titles-and-summaries = Buscar en títulos y resúmenes
item-list-search = Buscar
item-list-group = Grupo
item-list-all-groups = Todos
item-list-sort = Orden
item-list-newest-first = Más recientes primero
item-list-oldest-first = Más antiguos primero
item-list-chats-started-by-me = Chats que he iniciado
item-list-matches = Elementos coincidentes: { $total }
item-list-previous = Anterior
item-list-next = Siguiente
item-list-page-of = Página { $page } de { $pages }
item-list-no-chat-matches = Ningún chat coincide con la búsqueda y los filtros.
item-list-no-board-matches = Ningún tablero coincide con la búsqueda y el grupo.
item-list-running = En curso
ai-chat-homepage-hoover-search-ai-chat = Búsqueda Hoover - Chat de IA
ai-chat-homepage-what-are-you-researching = ¿Qué estás investigando?
ai-chat-homepage-view-all-conversations = Ver todas las conversaciones
ai-chat-homepage-starting-conversation-u = Iniciando la conversación…
ai-chat-homepage-investigation-boards = Tableros de investigación
ai-chat-homepage-new-board = Tablero nuevo
ai-chat-homepage-boards-list = Lista de tableros
ai-chat-homepage-loading-boards-u = Cargando tableros…
ai-chat-homepage-could-not-load-the-boards = No se pudieron cargar los tableros: { $user_facing_message_e }
ai-chat-homepage-you-have-no-board-a = No tienes ningún tablero. Un tablero ejecuta una investigación larga como una secuencia de exploraciones del agente, y tú revisas sus respuestas.
ai-chat-homepage-updated = Actualizado { $format_utc_ms_board_updated_ms }
ai-chat-session-hoover-search-ai-chat = Búsqueda Hoover - Chat de IA
ai-chat-session-this-conversation-could-not-be = No se pudo cargar esta conversación.
ai-chat-session-loading-u = Cargando…
ai-chat-session-u-chats = ← Chats
ai-chat-session-history = Historial
ai-chat-session-show-the-files-that-the = Mostrar los archivos que el asistente escribió en esta conversación
ai-chat-session-workspace = Espacio de trabajo
ai-chat-session-this-answer-was-interrupted-before = Esta respuesta se interrumpió antes de terminar, porque la página o el servidor se detuvo durante el turno. Vuelve a preguntar para reintentar.
ai-chat-session-dismiss = Descartar
ai-chat-session-board-explore-chats-are-read = Los chats de exploración de un tablero son de solo lectura.{" "}
ai-chat-session-open-the-board = Abrir el tablero
chat-locked-options-on = { $label }: activado
chat-locked-options-off = { $label }: desactivado
chat-tool-cards-running-u = en curso…
cards-result-cards-quote-found = Cita textual encontrada
cards-result-cards-quote-not-found = Cita textual no encontrada
cards-result-cards-quote-not-checked = Cita textual sin comprobar
web-search-card-results = { $results_len } resultados
chat-tool-disclosure-running-u = en curso…
chat-transcript-call = llamada
chat-transcript-calls = llamadas
ai-chat-board-a-board-without-collections-needs = Un tablero sin colecciones necesita herramientas de internet.
ai-chat-board-of = { $snap_explores_used } de { $snap_max_explores }
ai-chat-board-assessment-2 = evaluación { $number }
ai-chat-history-messages = { $s_message_count ->
    [one] { $s_message_count } mensaje
    *[other] { $s_message_count } mensajes
    }

web-search-card-reranked-in = El cross-encoder reordenó los resultados en { $ms } ms.
web-search-card-engine-results = { $name }: { $count } en { $ms } ms
web-search-card-score-was-rank = puntuación { $score } · antes RRF #{ $rank }
chat-activity-the-turn-waits-for-a = El turno espera un hueco libre de modelo.
chat-activity-the-turn-waits-for-a-2 = El turno espera un hueco libre de herramienta.
chat-locked-options-start-a-new-chat-to = Inicia un chat nuevo para cambiar este ajuste.
chat-locked-options-internet-tools = Herramientas de internet
chat-session-card-new-chat = Chat nuevo
chat-tool-cards-first-frame-of-the-video = Primer fotograma del vídeo
chat-tool-cards-screenshot-of = Captura de pantalla de
chat-tool-cards-image = Imagen
cards-result-cards-the-agent-asked-a-question = El agente hizo una pregunta.
chat-transcript-hide = Ocultar
chat-transcript-show = Mostrar
chat-transcript-unverified-quote-the-quoted-span = Cita textual sin verificar. El fragmento citado es demasiado corto para comprobarlo.
chat-transcript-unverified-quote-the-document-text = Cita textual sin verificar. No se pudo leer el texto del documento.
chat-transcript-unverified-quote-this-wording-was = Cita textual sin verificar. Esta redacción no se encontró en el documento.
chat-board-create-select-a-collection-or-turn = Selecciona una colección o activa las herramientas de internet.
chat-board-create-select-at-least-one-collection = Selecciona al menos una colección.
ai-chat-board-active = Activo
ai-chat-board-paused = En pausa
ai-chat-board-waits-for-review = Espera revisión
ai-chat-board-completed = Completado
ai-chat-board-dropped = Descartado
ai-chat-board-unknown = Desconocido
ai-chat-board-pause-the-board = Pausar el tablero
ai-chat-board-resume-the-board = Reanudar el tablero
ai-chat-board-none = Ninguno
ai-chat-board-reopen-with-the-remaining-budget = Reabrir con el presupuesto restante
ai-chat-board-finding = Hallazgo
ai-chat-board-why-the-correction-is-wrong = Por qué la corrección es incorrecta
ai-chat-board-reject-correction = Rechazar la corrección
ai-chat-board-why-the-finding-is-wrong = Por qué el hallazgo es incorrecto
ai-chat-board-reject-finding = Rechazar el hallazgo
ai-chat-board-answer = Respuesta
ai-chat-board-proposed-answer = Respuesta propuesta
ai-chat-homepage-active = Activo
ai-chat-homepage-paused = En pausa
ai-chat-homepage-waits-for-review = Espera revisión
ai-chat-homepage-completed = Completado
ai-chat-homepage-dropped = Descartado
ai-chat-homepage-unknown = Desconocido
cards-result-cards-submitted-by-board = Enviado por el tablero: un hallazgo { $kind ->
        [sourced] con fuentes
        [inferred] inferido
        [not_found] de «no encontrado»
       *[other] de tipo desconocido
    } del informe
cards-result-cards-finding-for-board = Un hallazgo { $kind ->
        [sourced] con fuentes
        [inferred] inferido
        [not_found] de «no encontrado»
       *[other] de tipo desconocido
    } para el tablero
chat-transcript-compacting = Compactando el contexto: de { $before } tokens a un objetivo de { $target }.
chat-transcript-compaction-failed = El resumen de los pasos anteriores falló. El modelo recibió los pasos anteriores sin cambios, { $after } tokens.
chat-transcript-compacted = Contexto compactado: { $steps } pasos resumidos, de { $before } a { $after } tokens.
ai-chat-board-reopen-with-more = Reabrir con { $grant } exploraciones más
ai-chat-board-goal-number = Objetivo { $number }
ai-chat-board-from-assessment-on = De la evaluación { $number } del { $date }.
ai-chat-board-from-assessment = De la evaluación { $number }.
chat-board-create-goal-2 = Objetivo { $index_1 }
ai-chat-session-lost-contact-with-the-chat = se perdió el contacto con el chat: { $e }
ai-chat-session-could-not-stop-the-answer = no se pudo detener la respuesta: { $e } — sigue en curso
ai-chat-board-later-assessments-dropped-an-answer = { $n } evaluaciones posteriores descartaron una respuesta para este objetivo:
ai-chat-board-prompt-and-completion-tokens = { $a_prompt_tokens } tokens de prompt y { $a_completion_tokens } de respuesta
ai-chat-homepage-completed-goals-not-answered = Completado, { $n } objetivos sin respuesta
board-graph-intent = intención, { $state }
chat-workspace-pane-characters = { $chars } caracteres
chat-transcript-running-tool = { $tool_run_summary_messages_start_end_run_ } + { $joined_live_end } { $if_joined_live_end_1_tr_chat_transcript_ } a herramientas en ejecución
chat-transcript-running-tool-2 = { $turn_tool_rows_len } { $if_turn_tool_rows_len_1_tr_chat_transcri } a herramientas en ejecución
chat-transcript-answered-after-failed-attempt = Respondió tras { $retries_len } { $retries_len ->
        [one] intento fallido
       *[other] intentos fallidos
    }{ $if_retries_len_1_else_s ->
       *[other] {""}
    }
chat-transcript-failed-attempt = { $retries_len } { $retries_len ->
        [one] intento fallido
       *[other] intentos fallidos
    }{ $if_retries_len_1_else_s ->
       *[other] {""}
    }
chat-transcript-version-2 = { $report_name }, versión { $report_version }
tool-run-summary-searched = { $n ->
        [one] buscó { $n } término
       *[other] buscó { $n } términos
    }
tool-run-summary-read = { $n ->
        [one] leyó { $n } documento
       *[other] leyó { $n } documentos
    }
tool-run-summary-searched-the-web-for = { $n ->
        [one] buscó { $n } término en la web
       *[other] buscó { $n } términos en la web
    }
tool-run-summary-read-web = { $n ->
        [one] leyó { $n } página web
       *[other] leyó { $n } páginas web
    }
tool-run-summary-browser = { $n ->
        [one] { $n } acción del navegador
       *[other] { $n } acciones del navegador
    }
tool-run-summary-listed-the-entities-of = { $n ->
        [one] enumeró las entidades de { $n } documento
       *[other] enumeró las entidades de { $n } documentos
    }
tool-run-summary-cited = { $n ->
        [one] citó { $n } documento
       *[other] citó { $n } documentos
    }
tool-run-summary-cited-web = { $n ->
        [one] citó { $n } página web
       *[other] citó { $n } páginas web
    }
tool-run-summary-read-and-tool-texts = { $n ->
        [one] leyó { $n } habilidad y textos de herramientas
       *[other] leyó { $n } habilidades y textos de herramientas
    }
tool-run-summary-saved = { $n ->
        [one] guardó { $n } nota
       *[other] guardó { $n } notas
    }
tool-run-summary-todo-list = { $n ->
        [one] { $n } llamada a la lista de tareas
       *[other] { $n } llamadas a la lista de tareas
    }
tool-run-summary-to-the-agent = { $n ->
        [one] { $n } instrucción al agente
       *[other] { $n } instrucciones al agente
    }
tool-run-summary-other = { $n ->
        [one] { $n } otra llamada
       *[other] { $n } otras llamadas
    }
tool-run-summary-failed = { $failures } fallidas
tool-run-summary-took = tardó { $duration_text_ms }
chat-session-card-messages = { $session_message_count ->
    [one] { $session_message_count } mensaje
    *[other] { $session_message_count } mensajes
    }

chat-tool-disclosure-item = { $count ->
        [one] { $count } elemento
       *[other] { $count } elementos
    }
chat-tool-disclosure-field = { $count ->
        [one] { $count } campo
       *[other] { $count } campos
    }
chat-tool-disclosure-searched-collections = buscó en colecciones{ $filters }
chat-tool-disclosure-searched-collections-2 = buscó en colecciones · { $query }{ $filters }
chat-tool-disclosure-cited-documents = citó { $n } documentos
chat-tool-disclosure-read-document = leyó el documento · { $path }
chat-tool-disclosure-searched-the-web = buscó en la web · { $q }
chat-tool-disclosure-opened-page = abrió la página · { $u }
chat-tool-disclosure-whois = whois · { $d }
chat-tool-disclosure-called = llamó a { $other }
chat-tool-disclosure-called-2 = llamó a { $other } · { $short }
cards-browser-card-opened = abrió { $url }
cards-browser-card-could-not-open = no pudo abrir { $url }
cards-browser-card-clicked = hizo clic en { $element }
cards-browser-card-could-not-click = no pudo hacer clic en { $element }
cards-browser-card-typed-into = escribió en { $element }
cards-browser-card-could-not-type-into = no pudo escribir en { $element }
cards-browser-card-typed = escribió «{ $text }»
cards-browser-card-could-not-type = no pudo escribir «{ $text }»
cards-browser-card-pressed = pulsó { $key }
cards-browser-card-could-not-press = no pudo pulsar { $key }
cards-browser-card-chose-an-option-in = eligió una opción en { $element }
cards-browser-card-could-not-choose-an-option = no pudo elegir una opción en { $element }
cards-browser-card-hovered = pasó el cursor sobre { $element }
cards-browser-card-could-not-hover = no pudo pasar el cursor sobre { $element }
cards-browser-card-failed = { $bare } — falló
cards-entities-card-listed-entities-document = enumeró entidades · { $count } documento{ $if_count_1_else_s }
chat-tool-cards-read-more-part-of = read_more · parte { $part } de { $name } #{ $seq }
cards-result-cards-documents = {" "}· { $value } documentos
cards-result-cards-forms = { $tool_name } · { $forms } variantes
cards-result-cards-in = {" "}en { $collections }
cards-result-cards-page = {" "}· página { $value }
cards-result-cards-cite-documents-documents-quotes-not = cite_documents · { $citations_len } documentos · { $missing } citas textuales no encontradas
cards-result-cards-version-unchanged = { $tool_name } · versión { $version } · sin cambios
cards-result-cards-version = { $tool_name } · versión { $version }
web-search-card-results-in-after-deduplication = { $json_u64_doc_total_before_dedupe } resultados de entrada, { $json_u64_doc_total_after_dedupe } tras eliminar duplicados

board-status-on = Activado

board-status-off = Desactivado

chat-transcript-generic-tool = la herramienta

group-picker-loading-groups-u = Cargando grupos…
group-picker-group = Grupo
item-creator = Iniciado por
group-picker-you-are-not-in-a-group = No estás en ningún grupo que pueda contener chats de IA y tableros. Pide a un administrador que te añada a uno.
ai-chat-homepage-members-of-the-group-can-read = Todos los miembros del grupo pueden leer y continuar este chat.
chat-board-create-members-of-the-group-can-read = Todos los miembros del grupo pueden leer este tablero y actuar en él.
