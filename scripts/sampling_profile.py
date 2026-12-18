"""
Perfil empírico de la población de gold, para diseñar la muestra de verificación.

La pregunta que contesta no es "¿qué distribución con nombre sigue la edad?"
(eso es del modelo de supervivencia, después), sino lo que hace falta para
repartir la muestra de `verificacion_cierre.md` §4.4:

1. **Cuántos negocios hay en cada estrato** de `agents/survival/muestreo.py`
   (los mismos cuatro, el mismo filtro de población), que es el `N_h`.
2. **Cómo se reparten** `edad_anios`, `meses_sin_aparecer`,
   `dias_alta_a_primera` y el año de alta dentro de cada estrato: cuantiles,
   media, desviación, asimetría y curtosis, más histogramas. La asimetría y
   las colas dicen si la edad media necesita más muestra que una proporción.
3. **Si la fecha de alta es creíble**, negocio por negocio: cuántas fechas
   distintas le dio INEGI entre cortes, si alguna fue posterior a su propio
   corte, y si apareció antes de darse de alta. Si los negocios "viejos" son
   sobre todo fechas inestables, estratificar por edad sería estratificar por
   error de captura, y este script es el que lo delata.
4. **Amontonamiento** (heaping) de la fecha: picos en enero o en años
   terminados en 0 y 5, por estrato y por formato de origen de
   `fecha_alta_str`. Es la huella de fechas imputadas.
5. **Las celdas estrato × tramo de edad** (cuartiles de la población) y tres
   repartos de la muestra sobre ellas: proporcional, Neyman y "precisión por
   celda". Con la misma `p` en todas las celdas Neyman coincide con el
   proporcional; deja de coincidir cuando se le pasan las tasas del piloto
   con `--p-estrato`.

Solo lectura: crea una tabla TEMPORAL de sesión (`_pob`, una fila por
negocio de la población) para no repetir el agregado caro, y nada más. El
trabajo pesado lo hace Postgres; a Python solo llegan agregados chicos.

Dos barridos de `silver.establecimientos` (los cortes con CLEE, ~51.5M
filas): uno para la calidad de la fecha por negocio y otro para los formatos
de `fecha_alta_str`. `--sin-silver` los salta y deja la calidad en lo que
gold sabe solo (`sin_fecha` / `inconsistente` / `no_evaluada`).

Uso (en indominus):
    docker compose run --rm tools python scripts/sampling_profile.py
    docker compose run --rm tools python scripts/sampling_profile.py --n-total 3000 \\
        --p-estrato "cerrado|reocupado=0.3" --indeterminados 0.5

Salida: `analysis/sampling_profile/` (versionada en git: README.md con el
reporte, `resumen.json` y un CSV por tabla). Log:
`data/etl_sampling_profile.log`.
"""

import json
import math
import os
import sys
from datetime import datetime
from pathlib import Path
from statistics import NormalDist

import polars as pl
import typer
from sqlalchemy import text
from sqlalchemy.engine import Connection

# Ejecutable directo: mismo patron que los otros scripts para resolver `src`.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agents.survival.muestreo import ESTRATOS, FILTRO_POBLACION, sql_estrato  # noqa: E402
from src.shared.config import settings  # noqa: E402
from src.shared.db.query import fetch_df  # noqa: E402
from src.shared.db.session import get_engine  # noqa: E402
from src.shared.logging import get_stage_logger  # noqa: E402

logger = get_stage_logger(__name__, Path("./data/etl_sampling_profile.log"))

app = typer.Typer(help="Perfil empirico de gold para disenar la muestra de verificacion")

OUT_DIR = settings.PROJECT_ROOT / "analysis" / "sampling_profile"
"""Destino por defecto. Vive FUERA de `data/` porque se versiona: se sube
desde indominus y se baja en la Mac. Es un artefacto chico (agregados), no
datos de negocios individuales."""

TABLA_POB = "_pob"
"""Tabla temporal de sesión con una fila por negocio de la población. Se
materializa una vez porque la calidad de la fecha sale de un GROUP BY sobre
~51.5M hechos, y la consultan todos los resúmenes siguientes."""

PERCENTILES: tuple[float, ...] = (0.01, 0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99)
"""Cuantiles que se reportan de cada variable. Incluye las colas (1% y 99%)
porque son las que decide si la media se comporta como normal."""

VARIABLES: dict[str, str] = {
    "edad_anios": "edad",
    "meses_sin_aparecer": "meses_sin_aparecer",
    "dias_alta_a_primera": "dias_alta_a_primera",
    "anio_alta": "anio_alta",
}
"""Variable reportada -> columna de `_pob` (todas float8 allí)."""

EDAD_TOPE_HISTOGRAMA = 60
"""Años a partir de los cuales el histograma de edad junta todo en una barra.
Es de presentación: los cuantiles y momentos usan el valor sin truncar."""

FORMATO_FECHA_SQL = r"""CASE
    WHEN fecha_alta_str IS NULL OR btrim(fecha_alta_str) = '' THEN 'vacio'
    WHEN fecha_alta_str ~ '^\d{4}-\d{2}$' THEN 'YYYY-MM'
    WHEN fecha_alta_str ~ '^\d{4}-\d{2}\s+$' THEN 'YYYY-MM_espacio'
    WHEN fecha_alta_str ~ '^\d{4} \d{2}$' THEN 'YYYY MM'
    WHEN fecha_alta_str ~ '^\d{4}_\d{2}$' THEN 'YYYY_MM'
    WHEN fecha_alta_str ~ '^[A-ZÁÉÍÓÚÑ]+ \d{4}$' THEN 'MES AAAA'
    WHEN fecha_alta_str ~ '^\d{2}/\d{2}/\d{4}$' THEN 'DD/MM/YYYY'
    ELSE 'otro'
END"""
"""Los seis formatos de `fecha_alta_str` que normaliza `transformers/enrich.py`,
más `vacio` y `otro`. Se clasifican aquí en SQL (y no se importan los regex de
enrich) porque enrich trabaja en Polars y la sintaxis de regex de Postgres
difiere; si enrich gana un formato, este CASE lo reporta como `otro`, que es
justo la alerta que se quiere."""

CALIDAD_CON_SILVER = """CASE
    WHEN g.fecha_alta IS NULL THEN 'sin_fecha'
    WHEN g.dias_alta_a_primera < 0 OR c.fecha_futura THEN 'inconsistente'
    WHEN c.n_fechas > 1 THEN 'inestable'
    ELSE 'confiable'
END"""
"""Clase de calidad de la fecha de alta de un negocio, de peor a mejor:

- `sin_fecha`: gold no tiene ninguna fecha admisible.
- `inconsistente`: apareció antes de darse de alta, o en algún corte INEGI le
  puso una fecha posterior al propio corte (imposible por definición).
- `inestable`: INEGI le dio más de una fecha distinta entre cortes; gold se
  queda con la mínima, pero la fecha no es un dato firme.
- `confiable`: una sola fecha en todos los cortes y consistente.
"""

CALIDAD_SIN_SILVER = """CASE
    WHEN g.fecha_alta IS NULL THEN 'sin_fecha'
    WHEN g.dias_alta_a_primera < 0 THEN 'inconsistente'
    ELSE 'no_evaluada'
END"""
"""La misma clasificación con lo que gold sabe solo (`--sin-silver`)."""


def _sql_poblacion(con_silver: bool) -> str:
    """El `CREATE TEMP TABLE` de la población, con o sin la calidad de silver.

    Args:
        con_silver: si se barre `silver.establecimientos` para medir la
            estabilidad de la fecha por negocio.

    Returns:
        str: sentencia SQL.
    """
    if con_silver:
        cte = """WITH calidad AS (
            SELECT clee,
                   count(DISTINCT fecha_alta_date) AS n_fechas,
                   coalesce(bool_or(fecha_alta_date > period), false) AS fecha_futura,
                   max(fecha_alta_date) - min(fecha_alta_date) AS rango_dias
            FROM silver.establecimientos
            WHERE clee IS NOT NULL AND clee <> ''
            GROUP BY clee
        )"""
        join = "LEFT JOIN calidad c ON c.clee = g.clee"
        calidad = CALIDAD_CON_SILVER
        extras = "c.n_fechas, c.rango_dias"
    else:
        cte, join, calidad = "", "", CALIDAD_SIN_SILVER
        extras = "NULL::bigint AS n_fechas, NULL::int AS rango_dias"
    return f"""
        CREATE TEMP TABLE {TABLA_POB} AS
        {cte}
        SELECT g.clee,
               {sql_estrato()} AS estrato,
               g.edad_anios::float8 AS edad,
               g.meses_sin_aparecer::float8 AS meses_sin_aparecer,
               g.dias_alta_a_primera::float8 AS dias_alta_a_primera,
               extract(year FROM g.fecha_alta)::float8 AS anio_alta,
               extract(month FROM g.fecha_alta)::int AS mes_alta,
               left(g.cve_geo_final, 2) AS cve_ent,
               {calidad} AS calidad,
               {extras}
        FROM gold.negocios_clee_oficial g
        {join}
        WHERE {FILTRO_POBLACION}
    """


def materializar_poblacion(conn: Connection, con_silver: bool) -> int:
    """Crea `_pob` y la analiza; devuelve cuántos negocios tiene.

    Args:
        conn: conexión; la temporal vive mientras viva la conexión.
        con_silver: ver `_sql_poblacion`.

    Returns:
        int: negocios de la población.
    """
    conn.execute(text(f"DROP TABLE IF EXISTS {TABLA_POB}"))
    conn.execute(text(_sql_poblacion(con_silver)))
    conn.execute(text(f"ANALYZE {TABLA_POB}"))
    return int(conn.execute(text(f"SELECT count(*) FROM {TABLA_POB}")).scalar_one())


def distribucion(conn: Connection, variable: str, columna: str) -> pl.DataFrame:
    """Cuantiles y momentos de una variable, por estrato y para el total.

    Asimetría y curtosis (en exceso: 0 = normal) salen de los momentos
    centrados estandarizados, con media y desviación poblacionales.

    Args:
        conn: conexión con `_pob` creada.
        variable: nombre a reportar.
        columna: columna de `_pob`.

    Returns:
        pl.DataFrame: una fila por grupo (los estratos + `total`).
    """
    pcts = ", ".join(str(p) for p in PERCENTILES)
    filas = []
    for grupo in ("estrato", "'total'"):
        df = fetch_df(
            conn,
            f"""
            WITH m AS (
                SELECT {grupo} AS grupo, avg({columna}) AS mu, stddev_pop({columna}) AS sd
                FROM {TABLA_POB} GROUP BY 1
            )
            SELECT {grupo} AS grupo,
                   count(*) AS n,
                   count(*) - count({columna}) AS nulos,
                   m.mu AS media,
                   m.sd AS desviacion,
                   min({columna}) AS minimo,
                   max({columna}) AS maximo,
                   percentile_cont(ARRAY[{pcts}]) WITHIN GROUP (ORDER BY {columna}) AS pcts,
                   avg(power(({columna} - m.mu) / nullif(m.sd, 0), 3)) AS asimetria,
                   avg(power(({columna} - m.mu) / nullif(m.sd, 0), 4)) - 3 AS curtosis_exceso
            FROM {TABLA_POB} p JOIN m ON m.grupo = {grupo.replace("estrato", "p.estrato")}
            GROUP BY 1, m.mu, m.sd
            ORDER BY 1
            """,
        )
        filas.append(df)
    df = pl.concat(filas, how="vertical_relaxed")
    columnas_pct = [f"p{round(p * 100):02d}" for p in PERCENTILES]
    pct_series = [
        pl.Series(nombre, [(v[i] if v is not None else None) for v in df["pcts"]], dtype=pl.Float64)
        for i, nombre in enumerate(columnas_pct)
    ]
    return (
        df.drop("pcts")
        .with_columns(pct_series)
        .with_columns(pl.lit(variable).alias("variable"))
        .select("variable", "grupo", pl.exclude("variable", "grupo"))
    )


def histograma(conn: Connection, expresion: str, por: str = "estrato") -> pl.DataFrame:
    """Conteos de una expresión de `_pob`, por grupo.

    Args:
        conn: conexión con `_pob` creada.
        expresion: SQL del valor a contar (ya discretizado).
        por: columna de agrupación.

    Returns:
        pl.DataFrame: `grupo`, `valor`, `n`, en formato largo.
    """
    return fetch_df(
        conn,
        f"""
        SELECT {por} AS grupo, {expresion} AS valor, count(*) AS n
        FROM {TABLA_POB}
        WHERE {expresion} IS NOT NULL
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
    )


def calidad_por_estrato(conn: Connection) -> pl.DataFrame:
    """Clase de calidad de la fecha de alta, por estrato, con su proporción.

    Args:
        conn: conexión con `_pob` creada.

    Returns:
        pl.DataFrame: `estrato`, `calidad`, `n`, `proporcion` (dentro del estrato).
    """
    df = fetch_df(
        conn,
        f"SELECT estrato, calidad, count(*) AS n FROM {TABLA_POB} GROUP BY 1, 2 ORDER BY 1, 2",
    )
    return df.with_columns((pl.col("n") / pl.col("n").sum().over("estrato")).alias("proporcion"))


def inestabilidad(conn: Connection) -> pl.DataFrame:
    """Qué tan inestable es la fecha de los inestables: fechas distintas y rango.

    Args:
        conn: conexión con `_pob` creada.

    Returns:
        pl.DataFrame: por estrato, cuántas fechas distintas y cuantiles del
        rango entre la mínima y la máxima, en meses.
    """
    return fetch_df(
        conn,
        f"""
        SELECT estrato,
               count(*) AS n_inestables,
               avg(n_fechas) AS fechas_distintas_promedio,
               max(n_fechas) AS fechas_distintas_max,
               percentile_cont(0.50) WITHIN GROUP (ORDER BY rango_dias / 30.44) AS rango_meses_p50,
               percentile_cont(0.90) WITHIN GROUP (ORDER BY rango_dias / 30.44) AS rango_meses_p90,
               max(rango_dias / 30.44) AS rango_meses_max
        FROM {TABLA_POB}
        WHERE calidad = 'inestable'
        GROUP BY 1 ORDER BY 1
        """,
    )


def formatos_de_fecha(conn: Connection) -> pl.DataFrame:
    """Formato de `fecha_alta_str` × corte × mes derivado, en los cortes con CLEE.

    Es por OBSERVACIÓN, no por negocio: el formato lo pone INEGI en cada
    corte. Cruzado con el mes deja ver si un formato concentra el
    amontonamiento.

    Args:
        conn: conexión de lectura.

    Returns:
        pl.DataFrame: `period`, `formato`, `mes`, `n`.
    """
    return fetch_df(
        conn,
        f"""
        SELECT CAST(period AS varchar) AS period,
               {FORMATO_FECHA_SQL} AS formato,
               extract(month FROM fecha_alta_date)::int AS mes,
               count(*) AS n
        FROM silver.establecimientos
        WHERE clee IS NOT NULL AND clee <> ''
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
        """,
    )


def indices_amontonamiento(meses: pl.DataFrame, anios: pl.DataFrame | None) -> pl.DataFrame:
    """Índices de amontonamiento por grupo.

    - `indice_enero` / `indice_julio`: conteo del mes entre el esperado si los
      doce meses pesaran igual. 1 = sin pico; 3 = el triple de lo esperado.
      Enero es el default típico de una fecha capturada solo con el año.
    - `whipple_anios`: índice de Whipple sobre el año (proporción de años
      terminados en 0 o 5, por 500). 100 = sin preferencia; 500 = todos.
      Se calcula sobre los años desde 1950 para que el arranque del registro
      no lo distorsione.

    Args:
        meses: histograma largo `grupo`, `valor` (mes 1-12), `n`.
        anios: histograma largo de años, o None si no aplica.

    Returns:
        pl.DataFrame: una fila por grupo.
    """
    m = meses.group_by("grupo").agg(
        pl.col("n").sum().alias("n"),
        pl.col("n").filter(pl.col("valor") == 1).sum().alias("_ene"),
        pl.col("n").filter(pl.col("valor") == 7).sum().alias("_jul"),
    )
    m = m.with_columns(
        (pl.col("_ene") / (pl.col("n") / 12)).alias("indice_enero"),
        (pl.col("_jul") / (pl.col("n") / 12)).alias("indice_julio"),
    ).drop("_ene", "_jul")
    if anios is None:
        return m.sort("grupo")
    a = (
        anios.filter(pl.col("valor") >= 1950)
        .group_by("grupo")
        .agg(
            (
                pl.col("n").filter((pl.col("valor").cast(pl.Int64) % 5) == 0).sum()
                / pl.col("n").sum()
                * 500
            ).alias("whipple_anios")
        )
    )
    return m.join(a, on="grupo", how="left").sort("grupo")


def cuartiles_edad(dist_edad: pl.DataFrame) -> tuple[float, float, float]:
    """Los cortes de los tramos de edad: cuartiles de la población total.

    Args:
        dist_edad: salida de `distribucion` para `edad_anios`.

    Returns:
        tuple[float, float, float]: p25, p50, p75.
    """
    total = dist_edad.filter(pl.col("grupo") == "total").row(0, named=True)
    return float(total["p25"]), float(total["p50"]), float(total["p75"])


def celdas(conn: Connection, cortes: tuple[float, float, float]) -> pl.DataFrame:
    """Negocios por estrato × tramo de edad × calidad de la fecha.

    Args:
        conn: conexión con `_pob` creada.
        cortes: p25, p50, p75 de la edad.

    Returns:
        pl.DataFrame: `estrato`, `tramo_edad`, `calidad`, `n`.
    """
    q1, q2, q3 = cortes
    return fetch_df(
        conn,
        f"""
        SELECT estrato,
               CASE WHEN edad IS NULL THEN 'Q0 sin edad'
                    WHEN edad < :q1 THEN 'Q1'
                    WHEN edad < :q2 THEN 'Q2'
                    WHEN edad < :q3 THEN 'Q3'
                    ELSE 'Q4' END AS tramo_edad,
               calidad,
               count(*) AS n
        FROM {TABLA_POB}
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
        """,
        {"q1": q1, "q2": q2, "q3": q3},
    )


def _redondeo_mayor_residuo(valores: list[float], total: int) -> list[int]:
    """Redondea una asignación fraccionaria a enteros que sumen `total`.

    Método del mayor residuo (Hamilton): piso de cada uno y las unidades que
    faltan a los de mayor parte fraccionaria.

    Args:
        valores: asignación fraccionaria.
        total: suma entera deseada.

    Returns:
        list[int]: asignación entera.
    """
    pisos = [math.floor(v) for v in valores]
    faltan = total - sum(pisos)
    orden = sorted(range(len(valores)), key=lambda i: valores[i] - pisos[i], reverse=True)
    for i in orden[:faltan]:
        pisos[i] += 1
    return pisos


def asignaciones(
    celdas_df: pl.DataFrame,
    n_total: int,
    p_default: float,
    p_estrato: dict[str, float],
    margen: float,
    indeterminados: float,
    z: float,
) -> pl.DataFrame:
    """Tres repartos de la muestra sobre las celdas estrato × tramo de edad.

    - `n_proporcional = n · N_h / N`: la muestra copia a la población. Deja casi
      vacíos los estratos chicos.
    - `n_neyman = n · N_h σ_h / Σ N_k σ_k`, con `σ_h = sqrt(p_h (1 − p_h))`:
      óptimo para la media global. Con la misma `p` en todas las celdas es
      idéntico al proporcional.
    - `n_precision`: lo que necesita CADA celda para su propio margen,
      `n0 = z² p(1−p) / e²`, corregido por población finita
      `n0 / (1 + (n0 − 1)/N_h)` e inflado por indeterminados `/(1 − r)`,
      con tope `N_h`. No suma `n_total`: dice cuánto costaría estimar cada
      celda por separado.

    Las dos primeras se reportan en negocios MUESTREADOS; los determinados
    esperados son `n · (1 − r)`.

    Args:
        celdas_df: salida de `celdas`.
        n_total: tamaño total a repartir.
        p_default: proporción esperada donde no se da otra.
        p_estrato: proporción esperada por estrato (del piloto).
        margen: margen deseado por celda, en proporción (0.05 = ±5 pts).
        indeterminados: tasa esperada de indeterminados `r`.
        z: cuantil normal del nivel de confianza.

    Returns:
        pl.DataFrame: una fila por celda con `N_h` y los tres repartos.
    """
    c = (
        celdas_df.group_by("estrato", "tramo_edad")
        .agg(pl.col("n").sum().alias("N_h"))
        .sort("estrato", "tramo_edad")
    )
    estratos = c["estrato"].to_list()
    big_n = c["N_h"].to_list()
    p = [p_estrato.get(e, p_default) for e in estratos]
    sigma = [math.sqrt(x * (1 - x)) for x in p]
    total_n = sum(big_n)

    prop = _redondeo_mayor_residuo([n_total * nh / total_n for nh in big_n], n_total)
    pesos = [nh * s for nh, s in zip(big_n, sigma, strict=True)]
    suma_pesos = sum(pesos) or 1.0
    neyman = _redondeo_mayor_residuo([n_total * w / suma_pesos for w in pesos], n_total)

    precision = []
    for nh, ph in zip(big_n, p, strict=True):
        n0 = z**2 * ph * (1 - ph) / margen**2
        n_fpc = n0 / (1 + (n0 - 1) / nh) if nh > 0 else 0.0
        precision.append(min(nh, math.ceil(n_fpc / (1 - indeterminados))))

    return c.with_columns(
        pl.Series("p_esperada", p),
        pl.Series("peso_poblacion", [nh / total_n for nh in big_n]),
        pl.Series("n_proporcional", prop),
        pl.Series("n_neyman", neyman),
        pl.Series("n_precision", precision),
    )


def _parsear_p_estrato(valores: list[str]) -> dict[str, float]:
    """Convierte `["cerrado|reocupado=0.3", ...]` en un dict validado.

    Args:
        valores: pares `estrato=p` de la línea de comandos.

    Returns:
        dict[str, float]: proporción esperada por estrato.
    """
    validos = {e for e, _ in ESTRATOS}
    salida: dict[str, float] = {}
    for v in valores:
        estrato, _, num = v.partition("=")
        if estrato not in validos:
            raise typer.BadParameter(f"estrato desconocido {estrato!r}; validos: {sorted(validos)}")
        p = float(num)
        if not 0 < p < 1:
            raise typer.BadParameter(f"p de {estrato} fuera de (0, 1): {p}")
        salida[estrato] = p
    return salida


def _escribir_csv(df: pl.DataFrame, destino: Path) -> None:
    """Escribe un CSV y lo deja editable por el usuario del host.

    El contenedor corre como root; sin el chmod, el usuario de indominus (sin
    sudo) no podría sobrescribir ni borrar el archivo después.

    Args:
        df: tabla a escribir.
        destino: ruta del CSV.
    """
    df.write_csv(destino, float_precision=4)
    os.chmod(destino, 0o666)


def _tabla_md(df: pl.DataFrame, decimales: int = 2) -> str:
    """Una tabla Markdown a partir de un DataFrame chico.

    Args:
        df: tabla a convertir.
        decimales: decimales de las columnas flotantes.

    Returns:
        str: tabla en Markdown.
    """

    def fmt(v: object) -> str:
        if v is None:
            return ""
        if isinstance(v, float):
            return f"{v:,.{decimales}f}"
        if isinstance(v, int):
            return f"{v:,}"
        return str(v)

    cab = "| " + " | ".join(df.columns) + " |"
    sep = "|" + "|".join("---" for _ in df.columns) + "|"
    filas = ["| " + " | ".join(fmt(v) for v in fila) + " |" for fila in df.iter_rows()]
    return "\n".join([cab, sep, *filas])


def _reporte_md(r: dict, tablas: dict[str, pl.DataFrame]) -> str:
    """El README del directorio de salida: lo que se lee primero en la Mac.

    Args:
        r: el resumen (parámetros y metadatos).
        tablas: las tablas a incrustar.

    Returns:
        str: documento Markdown.
    """
    edad = tablas["distribuciones"].filter(pl.col("variable") == "edad_anios")
    edad = edad.select(
        "grupo", "n", "nulos", "media", "desviacion", "p05", "p25", "p50", "p75", "p95",
        "asimetria", "curtosis_exceso",
    )
    ausencia = tablas["distribuciones"].filter(pl.col("variable") == "meses_sin_aparecer")
    ausencia = ausencia.select("grupo", "n", "media", "p25", "p50", "p75", "maximo")
    calidad = tablas["calidad_fecha"].pivot(on="calidad", index="estrato", values="proporcion")
    asign = tablas["asignacion"].select(
        "estrato", "tramo_edad", "N_h", "p_esperada", "n_proporcional", "n_neyman", "n_precision"
    )
    q1, q2, q3 = r["cortes_edad"]
    partes = [
        "# Perfil de la población para la muestra de verificación",
        "",
        f"Generado por `scripts/sampling_profile.py` el {r['generado']} sobre la base "
        f"`{r['db']}`. Ventana de gold: {r['ventana']} (reglas `{r['version_reglas']}`).",
        "",
        f"**Población** (filtro de `muestreo.FILTRO_POBLACION`): {r['poblacion']:,} negocios. "
        f"Calidad de la fecha medida contra silver: {'sí' if r['con_silver'] else 'no'}.",
        "",
        "## Estratos",
        "",
        _tabla_md(tablas["poblacion_estratos"], 4),
        "",
        "## Edad (años, de `fecha_alta` al último corte observado)",
        "",
        "Asimetría 0 y curtosis en exceso 0 serían una normal. Una asimetría alta "
        "pide más muestra para estimar la edad media que para estimar una proporción.",
        "",
        _tabla_md(edad),
        "",
        "## Meses sin aparecer",
        "",
        _tabla_md(ausencia),
        "",
        "## Calidad de la fecha de alta (proporción dentro del estrato)",
        "",
        "`confiable`: una sola fecha en todos los cortes. `inestable`: INEGI le dio "
        "varias. `inconsistente`: apareció antes de darse de alta o tuvo una fecha "
        "posterior a su corte. `sin_fecha`: ninguna admisible.",
        "",
        _tabla_md(calidad, 4),
        "",
    ]
    if "inestabilidad" in tablas:
        partes += [
            "Los inestables, cuánto varía su fecha:",
            "",
            _tabla_md(tablas["inestabilidad"]),
            "",
        ]
    partes += [
        "## Amontonamiento de la fecha",
        "",
        "`indice_enero` = 1 sin pico; `whipple_anios` = 100 sin preferencia por años "
        "terminados en 0 o 5, 500 todos.",
        "",
        _tabla_md(tablas["amontonamiento_estrato"]),
        "",
    ]
    if "amontonamiento_formato" in tablas:
        partes += ["Por formato de `fecha_alta_str`:", "", _tabla_md(tablas["amontonamiento_formato"]), ""]
    partes += [
        "## Reparto de la muestra (estrato × tramo de edad)",
        "",
        f"Tramos por cuartiles de la edad: Q1 < {q1:.2f} ≤ Q2 < {q2:.2f} ≤ Q3 < {q3:.2f} ≤ Q4. "
        f"Parámetros: n = {r['parametros']['n_total']:,}, p por defecto = "
        f"{r['parametros']['p_default']}, p por estrato = {r['parametros']['p_estrato'] or '—'}, "
        f"margen por celda = ±{r['parametros']['margen'] * 100:.1f} pts, indeterminados "
        f"r = {r['parametros']['indeterminados']}, confianza = {r['parametros']['confianza']}.",
        "",
        "- `n_proporcional`: copia a la población.",
        "- `n_neyman`: óptimo para la cifra global; igual al proporcional si todas las p son iguales.",
        "- `n_precision`: lo que pide cada celda para su propio margen (no suma n).",
        "",
        _tabla_md(asign, 2),
        "",
        f"Suma de `n_precision`: {int(asign['n_precision'].sum()):,} negocios.",
        "",
        "## Archivos",
        "",
        *[f"- `{nombre}.csv`" for nombre in sorted(tablas)],
        "- `resumen.json`: parámetros y metadatos de esta corrida.",
        "",
    ]
    return "\n".join(partes)


@app.command()
def run(
    n_total: int = typer.Option(2000, "--n-total", help="Tamaño total de la muestra a repartir."),
    p_default: float = typer.Option(
        0.5, "--p", help="Proporción esperada (0.5 = peor caso) donde no se da otra."
    ),
    p_estrato: list[str] = typer.Option(
        [], "--p-estrato", help="Proporción por estrato, p.ej. 'cerrado|reocupado=0.3'. Repetible."
    ),
    margen: float = typer.Option(0.05, "--margen", help="Margen por celda (0.05 = ±5 pts)."),
    indeterminados: float = typer.Option(
        0.4, "--indeterminados", help="Tasa esperada de indeterminados del agente."
    ),
    confianza: float = typer.Option(0.95, "--confianza", help="Nivel de confianza."),
    con_silver: bool = typer.Option(
        True,
        "--silver/--sin-silver",
        help="Medir la estabilidad de la fecha contra silver (dos barridos de ~51.5M filas).",
    ),
    out: Path = typer.Option(OUT_DIR, "--out", help="Directorio de salida."),
) -> None:
    """Perfila la población de gold y escribe el reporte en `analysis/`."""
    if not 0 <= indeterminados < 1:
        raise typer.BadParameter("--indeterminados tiene que estar en [0, 1)")
    if not 0 < p_default < 1:
        raise typer.BadParameter("--p tiene que estar en (0, 1)")
    p_por_estrato = _parsear_p_estrato(p_estrato)
    z = NormalDist().inv_cdf(1 - (1 - confianza) / 2)

    out.mkdir(parents=True, exist_ok=True)
    tablas: dict[str, pl.DataFrame] = {}
    conn = get_engine().connect()
    try:
        meta = conn.execute(
            text(
                "SELECT ventana_cortes, version_reglas FROM gold.negocios_clee_oficial LIMIT 1"
            )
        ).first()
        if meta is None:
            raise typer.BadParameter("gold.negocios_clee_oficial esta vacia: corre --only gold")

        logger.info(
            "▶ materializando la poblacion"
            + (" (con la calidad de la fecha desde silver)..." if con_silver else "...")
        )
        poblacion = materializar_poblacion(conn, con_silver)
        logger.info(f"✔ poblacion: {poblacion:,} negocios")

        tablas["poblacion_estratos"] = fetch_df(
            conn,
            f"SELECT estrato, count(*) AS n FROM {TABLA_POB} GROUP BY 1 ORDER BY 1",
        ).with_columns((pl.col("n") / pl.col("n").sum()).alias("peso"))

        logger.info("▶ distribuciones...")
        tablas["distribuciones"] = pl.concat(
            [distribucion(conn, v, c) for v, c in VARIABLES.items()], how="vertical_relaxed"
        )

        logger.info("▶ histogramas...")
        tablas["hist_edad"] = histograma(
            conn, f"LEAST(floor(edad), {EDAD_TOPE_HISTOGRAMA})::int"
        )
        tablas["hist_anio_alta"] = histograma(conn, "anio_alta::int")
        tablas["hist_mes_alta"] = histograma(conn, "mes_alta")
        tablas["hist_meses_sin_aparecer"] = histograma(conn, "meses_sin_aparecer::int")
        tablas["hist_edad_por_calidad"] = histograma(
            conn, f"LEAST(floor(edad), {EDAD_TOPE_HISTOGRAMA})::int", por="calidad"
        )
        tablas["entidades"] = histograma(conn, "cve_ent")

        logger.info("▶ calidad de la fecha y amontonamiento...")
        tablas["calidad_fecha"] = calidad_por_estrato(conn)
        if con_silver:
            tablas["inestabilidad"] = inestabilidad(conn)
        tablas["amontonamiento_estrato"] = indices_amontonamiento(
            tablas["hist_mes_alta"], tablas["hist_anio_alta"]
        )
        if con_silver:
            logger.info("▶ formatos de fecha_alta_str en silver...")
            formatos = formatos_de_fecha(conn)
            tablas["formatos_fecha"] = formatos
            meses_formato = (
                formatos.filter(pl.col("mes").is_not_null())
                .group_by("formato", "mes")
                .agg(pl.col("n").sum())
                .rename({"formato": "grupo", "mes": "valor"})
            )
            tablas["amontonamiento_formato"] = indices_amontonamiento(meses_formato, None)

        logger.info("▶ celdas y repartos...")
        cortes = cuartiles_edad(tablas["distribuciones"].filter(pl.col("variable") == "edad_anios"))
        tablas["celdas"] = celdas(conn, cortes)
        tablas["asignacion"] = asignaciones(
            tablas["celdas"], n_total, p_default, p_por_estrato, margen, indeterminados, z
        )
    finally:
        conn.close()

    resumen = {
        "generado": datetime.now().isoformat(timespec="seconds"),
        "db": settings.POSTGRES_DB,
        "ventana": [str(d) for d in meta.ventana_cortes],
        "version_reglas": meta.version_reglas,
        "filtro_poblacion": FILTRO_POBLACION,
        "poblacion": poblacion,
        "con_silver": con_silver,
        "cortes_edad": list(cortes),
        "parametros": {
            "n_total": n_total,
            "p_default": p_default,
            "p_estrato": p_por_estrato,
            "margen": margen,
            "indeterminados": indeterminados,
            "confianza": confianza,
            "z": z,
        },
    }
    for nombre, df in tablas.items():
        _escribir_csv(df, out / f"{nombre}.csv")
    for nombre, contenido in (
        ("resumen.json", json.dumps(resumen, indent=2, ensure_ascii=False)),
        ("README.md", _reporte_md(resumen, tablas)),
    ):
        destino = out / nombre
        destino.write_text(contenido, encoding="utf-8")
        os.chmod(destino, 0o666)
    logger.info(f"✅ perfil escrito en {out}")


if __name__ == "__main__":
    app()
