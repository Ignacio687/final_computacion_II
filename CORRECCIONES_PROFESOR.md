# Correcciones ante el feedback del profesor (HashCoin)

Documento para la defensa oral. Resume el feedback, la auditoría en la rama `dev` (HEAD `6f17a22`) y las correcciones acotadas acordadas. No reemplaza `doc/` ni el spec del flujo de trabajo interno.

## 1. Propósito

Responder en oral qué dijo el profesor, qué se confirmó en el código, qué se corrigió y qué quedó fuera a propósito. El alcance es acotado: sin refactor de arquitectura.

## 2. Feedback del profesor

Tres frentes:

| Frente | Pedido |
|--------|--------|
| Sincronización | Revisar riesgos de carrera con los mecanismos del diseño (`asyncio`, `ProcessPoolExecutor`, `threading` + `queue.Queue`, locks, lock SQLite). |
| Errores / observabilidad | Descarte de inválidos, HTTP 400, no tragar excepciones en silencio, diferenciar tipos, loguear el peer. |
| IPv6 | Detectar de antemano con `getaddrinfo` (u equivalente) si el host puede usar IPv6, en lugar de tratar cualquier fallo de bind como “no hay IPv6”. |

## 3. Análisis — sincronización

**Confirmado:** los mecanismos que nombró el profesor están en el código. Cadena y mempool viven en SQLite; un `asyncio.Lock` (`chain_lock`) serializa admisión de txs y commit de bloques; un `threading.Lock` por `db_path` cubre cada operación de repositorio.

| Riesgo | Veredicto |
|--------|-----------|
| 1. Lectura/escritura SQLite concurrente | Mitigado |
| 2. Dos minados mismo padre/altura | Mitigado |
| 3. Misma tx aceptada dos veces | Mitigado |
| 4. Integrar cadena obsoleta | Mitigado |
| 5. Cruce hilo → event loop (`call_soon_threadsafe`) | Mitigado |
| 6. Deadlock / locks mal soltados | **Hueco real** |
| 7. Doble gasto del mismo saldo en un nodo | Mitigado |

**Hueco real:** en un reorg, `replace_chain` retiene el `threading.Lock` de SQLite y el filtro `validate` vuelve a pedirlo al reinsertar transacciones de usuario huérfanas. `threading.Lock` no se reentra → deadlock del hilo del event loop (reproducido en la auditoría).

**Fuera de este análisis como “bug a corregir”:** doble gasto entre dos nodos distintos antes de propagarse (cada nodo ya serializa check-and-act). Decisión P3: no entra en el alcance.

## 4. Análisis — errores

| Afirmación del feedback | Estado |
|-------------------------|--------|
| Descarte efectivo de sobres TCP inválidos | Confirmado (efecto: no se aplican) |
| `POST /tx` rechazada → HTTP 400 | Confirmado |
| Firma / tipo / payload inválidos vía `ValueError` de decode | Confirmado |
| “Tragar en silencio” | **Parcial** — solo un subconjunto de caminos |
| Categorías tipadas de error | Ausente |
| Logging JSON estructurado | Ausente (`TODO.md` lo lista como mejora futura) |

Caminos silenciosos (o con motivo solo en `DEBUG`) identificados para corregir observabilidad:

- `ValueError` de decode del sobre TCP (entrante: motivo en `DEBUG`; saliente: sin motivo).
- Fallos de escritura en `broadcast`.
- Excepción en la verificación de cadena (dispatcher → `False` sin log propio).
- `IntegrityError` al agregar al mempool.

Comportamiento que se **mantiene** ante sobre inválido (`ValueError` de decode): cerrar la conexión (no solo descartar el frame).

## 5. Análisis — IPv6

En `--bind-host auto`, el código abría IPv4 y luego intentaba IPv6 en `::`. **Cualquier** `OSError` del bind IPv6 se registraba como “IPv6 no disponible” y se seguía solo con IPv4 — incluido puerto ocupado (`EADDRINUSE`) o permiso (`EACCES` / `EPERM`).

Diseño acordado:

1. Preflight pasivo con `getaddrinfo` (`AF_INET6`, `AI_PASSIVE`, **sin** `AI_ADDRCONFIG` como compuerta).
2. Degradar a IPv4 solo si el preflight no da dirección usable, o si el bind falla con `EAFNOSUPPORT` / `EPROTONOSUPPORT` / `EADDRNOTAVAIL`.
3. Propagar `EADDRINUSE`, `EACCES`, `EPERM`, fallo de `IPV6_V6ONLY` / `ENOPROTOOPT` u `OSError` sin errno; y cerrar el IPv4 ya abierto.

**Limitación:** no se midió un host con IPv6 realmente deshabilitado; el filtro por errno es red de seguridad si `getaddrinfo` es optimista.

## 6. Decisiones

Ronda 1 (usuario: **1, 1, 1**):

| # | Tema | Decisión |
|---|------|----------|
| P1 | Alcance | Deadlock + logs acotados + preflight IPv6 (+ documento de defensa). |
| P2 | TCP inválido | Seguir cerrando la conexión; log visible con peer y motivo. |
| P3 | Doble gasto inter-nodo | No tocarlo. |

Orquestador (resumen):

- IPv6: preflight pasivo sin `AI_ADDRCONFIG`; errno estrecho para degradar.
- Sin refactor de los locks que cubren riesgos 1–5 y 7.
- El reorg debe terminar y poder reinsertar txs de usuario válidas sin reentrar el mismo `threading.Lock`.
- Cambios en rama de flujo; sin merge a `dev`/`main` ni push sin pedido explícito.
- Comportamientos nuevos cubiertos con pytest.
- `CORRECCIONES_PROFESOR.md` es entregable del repo del proyecto (pedido explícito del usuario).

Spec: **APROBADO** (2026-12-14).

## 7. Qué se corrigió (comportamiento acordado)

Primera redacción: describe el **comportamiento esperado post-corrección** según el spec aprobado. No afirma commits concretos de otras partes.

| RF / CA | Comportamiento esperado |
|---------|-------------------------|
| RF-01 / CA-01 | Un `replace_chain` con filtro de validación y al menos una tx de usuario huérfana válida termina **sin deadlock**; esa tx puede reinsertarse en el mempool si sigue válida. |
| RF-02 / CA-02 | Ante `ValueError` de decode del sobre TCP (entrante o saliente), log ≥ INFO con peer (host:puerto y/o `node_id`) y motivo, con `categoría=protocolo`. Entrante: se cierra la conexión. Saliente: no sigue leyendo frames de ese intento (el mantenimiento puede reconectar como hoy). |
| RF-03 / CA-03 | Caminos antes silenciosos dejan constancia en log con categoría: broadcast → `categoría=comunicación`; excepción en verificación de cadena → `categoría=validación`; `IntegrityError` al agregar al mempool → `categoría=persistencia`. Un fallo ya logueado no tumba el proceso del nodo. |
| RF-04 / CA-04 | En `--bind-host auto`, preflight IPv6 antes del bind; degradación solo por ausencia usable o errno de familia; `EADDRINUSE` / permiso / fallo `IPV6_V6ONLY` se propagan y se libera el IPv4 ya abierto. |
| RF-05 / CA-06 | Este documento en la raíz del repo. |

API HTTP pública: sin cambio de contrato (`POST /tx` sigue respondiendo 400 ante rechazo). Sin dependencias nuevas fuera de la stdlib ya usada.

## 8. Qué no se corrigió y por qué

| Ítem | Motivo |
|------|--------|
| Refactor de locks de riesgos 1–5 y 7 | Ya mitigados; el usuario pidió correcciones acotadas. |
| Logging JSON / excepciones tipadas nuevas | Fuera de alcance (P1 opción 3 rechazada); `TODO.md` lo deja como mejora futura. |
| Descartar solo el frame ante payload/tipo inválido | P2: se mantiene cerrar la conexión + log visible. |
| Doble gasto entre dos nodos distintos | P3: caso de red; cada nodo ya serializa. |
| Merge a `dev` / `main` o push remoto | Regla del flujo; solo con pedido explícito. |
| Reescritura de `TODO.md` / `doc/arquitectura.md` | El narrativo de defensa es este archivo. |

## 9. Cómo defenderlo en 2–3 minutos

1. **Sincronización:** “Los mecanismos del diseño están; de siete riesgos, seis ya estaban cubiertos. Había un deadlock real en el reorg: `replace_chain` retenía el lock de SQLite y `validate` lo pedía de nuevo. Eso se corrige para que el reorg termine y las txs huérfanas válidas puedan volver al mempool.”
2. **Errores:** “El descarte de sobres inválidos y el HTTP 400 ya estaban. El hueco era observabilidad: algunos caminos tragaban o dejaban el motivo en DEBUG. Se hace visible peer + motivo con categorías (`protocolo`, `comunicación`, `validación`, `persistencia`), sin pasar a logging JSON.”
3. **IPv6:** “En auto, cualquier OSError del bind IPv6 se trataba como ‘no hay IPv6’. Ahora hay preflight con `getaddrinfo` y solo se degrada por familia/dirección inutilizable; puerto ocupado o permiso fallan de verdad y se cierra el IPv4 ya abierto.”
4. **Cierre:** “No tocamos doble gasto inter-nodo ni refactor de arquitectura: el foco es el deadlock, logs acotados y detección IPv6 honesta.”

## 10. Fuentes

- Auditoría de código: rama `dev`, HEAD `6f17a22`.
- Spec aprobado y decisiones del flujo de correcciones del profesor (2026-12-13 / 2026-12-14).
- Investigaciones de ese flujo: mapa del repo, sincronización (riesgos 1–7), manejo de errores, IPv6 / `dual_stack`.
- Docs versionadas del proyecto citadas en esas auditorías (`TODO.md`, `doc/protocolo.md`, etc.).

No se usan como estado del sistema las guías locales excluidas de git (`GUIA_PRESENTACION.md`, `PLAN_IMPLEMENTACION.md`, etc.).
