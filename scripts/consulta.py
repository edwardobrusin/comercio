import requests
import pandas as pd
import time
import glob
import os
from tqdm import tqdm
import datetime
from pathlib import Path

def get_census_data(year, flow, api_key, cty_code):
    """
    Descarga los 12 meses de comercio exterior desde la API del Census Bureau.
    Retorna una tupla: (DataFrame con los datos o None, lista de meses que fallaron).
    """
    all_months = []
    meses_fallidos = []
    meses_consecutivos_204 = 0
    
    # Definir variables según el flujo para evitar errores 400
    if flow == 'imports':
        commodity_var = "I_COMMODITY"
        desc_var = "I_COMMODITY_LDESC"
        value_var = "GEN_VAL_MO"
    else: # exports
        commodity_var = "E_COMMODITY"
        desc_var = "E_COMMODITY_LDESC"
        value_var = "ALL_VAL_MO"

    for m in tqdm(range(1, 13), desc=f"Consultando {flow.upper()} {year}", leave=False, ncols=90, bar_format='{l_bar}{bar}| {n_fmt}/{total_fmt}'):
        month = f"{m:02d}"
        
        # Si ya van 2 meses futuros consecutivos sin contenido en el año actual, detener
        if meses_consecutivos_204 >= 2 and int(year) == datetime.datetime.now().year:
            break
            
        url = (f"https://api.census.gov/data/timeseries/intltrade/{flow}/statehs?"
               f"COMM_LVL=HS6&YEAR={year}&MONTH={month}&"
               f"get=STATE,CTY_CODE,{commodity_var},{desc_var},{value_var}&"
               f"CTY_CODE={cty_code}&key={api_key}")
        
        intentos = 0
        exito = False
        esperas = [3, 7, 15]
        
        while intentos < 4 and not exito:
            try:
                # Timeout generoso: 10s para conectar y 60s para recibir el stream de datos (que puede pesar > 15MB)
                response = requests.get(url, timeout=(10, 60))
                
                if response.status_code == 200:
                    data = response.json()
                    if isinstance(data, list) and len(data) > 1:
                        df = pd.DataFrame(data[1:], columns=data[0])
                        df['month'] = month
                        all_months.append(df)
                    exito = True
                    meses_consecutivos_204 = 0
                elif response.status_code == 204:
                    exito = True # Es normal para meses futuros sin publicar
                    meses_consecutivos_204 += 1
                elif response.status_code in [429, 500, 502, 503, 504]:
                    # Error temporal del servidor o saturación de peticiones: reintentar con backoff
                    intentos += 1
                    if intentos < 4:
                        time.sleep(esperas[intentos - 1])
                    else:
                        print(f"\n⚠️ Error persistente {response.status_code} en {flow} {year}-{month} tras 4 intentos.")
                        meses_fallidos.append(int(month))
                else:
                    # Error de cliente (400, 404, etc.): no reintentar
                    print(f"\nError {response.status_code} en {flow} {year}-{month}: {response.text[:200]}")
                    exito = True
            except requests.exceptions.RequestException as e:
                intentos += 1
                if intentos < 4:
                    time.sleep(esperas[intentos - 1])
                else:
                    print(f"\n⚠️ Fallo de conexión tras 4 intentos en {flow} {year}-{month}: {e}")
                    meses_fallidos.append(int(month))
        
        time.sleep(0.3)

    df_total = pd.concat(all_months, ignore_index=True) if all_months else None
    return df_total, meses_fallidos

def procesar_y_limpiar_datos(df, flujo, anio):
    """Aplica la limpieza estructural y de tipos en memoria (Códigos 1 y 2 unidos)."""
    # 1. Renombrar columnas dinámicamente
    renombrar_cols = {}
    for col in df.columns:
        if col.endswith('COMMODITY_LDESC') or col.endswith('_LDESC'):
            renombrar_cols[col] = 'DESC'
        elif col.endswith('COMMODITY'):
            renombrar_cols[col] = 'COMMODITY'
        elif col in ['GEN_VAL_MO', 'ALL_VAL_MO']:
            renombrar_cols[col] = 'VALOR'
        elif col == 'YEAR':
            renombrar_cols[col] = 'year'
        elif col == 'MONTH' and 'month' not in df.columns:
            renombrar_cols[col] = 'month'
    
    df = df.rename(columns=renombrar_cols)
    
    # 2. Limpieza y filtrado estricto ANTES de formatear con zfill
    df['COMMODITY'] = df['COMMODITY'].astype(str).str.strip()
    df = df[~df['COMMODITY'].isin(['ALL', 'nan', 'NaN', 'None', '<NA>', '', '-'])]
    df = df[df['COMMODITY'].str.isalnum()]
    
    # 3. Generar columnas requeridas (flow, year y Chapter)
    df['flow'] = flujo
    if 'year' not in df.columns:
        df['year'] = anio
        
    df['COMMODITY'] = df['COMMODITY'].str.zfill(6)
    df['Chapter'] = df['COMMODITY'].str[:2].str.zfill(2)
    
    if 'STATE' not in df.columns:
        df['STATE'] = '-'
    else:
        df['STATE'] = df['STATE'].fillna('-').astype(str)
        
    if 'DESC' not in df.columns:
        df['DESC'] = ''
    else:
        df['DESC'] = df['DESC'].fillna('').astype(str)
    
    # 4. Filtrado de esquema estricto (Auditoría temprana)
    columnas_req = ['STATE', 'COMMODITY', 'DESC', 'VALOR', 'month', 'flow', 'year', 'Chapter']
    df = df[columnas_req]
    
    # 5. Limpieza de tipos y formatos forzados para Streamlit/DuckDB
    df['VALOR'] = pd.to_numeric(df['VALOR'], errors='coerce').fillna(0).astype('float64')
    df['year'] = pd.to_numeric(df['year'], errors='coerce').fillna(anio).astype(int)
    df['month'] = pd.to_numeric(df['month'], errors='coerce').fillna(0).astype(int)
    
    # 6. Pre-concatenar descripciones
    df['COM_DESC'] = df['COMMODITY'] + " - " + df['DESC']
    
    return df

def obtener_anios_a_procesar(ruta_salida, carpeta, flujo):
    """Revisa los meses disponibles y aplica la regla de 3 meses o reanuda si hay brechas por socio y flujo."""
    archivos = glob.glob(os.path.join(ruta_salida, carpeta, f"census_{flujo}_*.parquet"))
    current_year = datetime.datetime.now().year
    
    if not archivos:
        # Si está vacío, extraemos el histórico completo
        return list(range(2010, current_year + 1))
    
    anios_existentes = set()
    for f in archivos:
        try:
            nombre = os.path.basename(f)
            anio_str = nombre.split('_')[2].replace('.parquet', '')
            anios_existentes.add(int(anio_str))
        except (IndexError, ValueError):
            continue
            
    if not anios_existentes:
        return list(range(2010, current_year + 1))
        
    max_year = max(anios_existentes)
    todos_los_anios = set(range(2010, current_year + 1))
    faltantes = sorted(list(todos_los_anios - anios_existentes))
    a_reprocesar = set(faltantes)
    
    # Revisar el archivo del año más reciente para aplicar regla de actualización dinámica
    archivo_reciente = os.path.join(ruta_salida, carpeta, f"census_{flujo}_{max_year}.parquet")
    try:
        # Carga ultra rápida leyendo solo la columna month
        df_recent = pd.read_parquet(archivo_reciente, columns=['month'])
        if not df_recent.empty and 'month' in df_recent.columns:
            max_month = df_recent['month'].max()
            # Regla de actualización dinámica: si el año reciente lleva <= 3 meses,
            # también reprocesar el año anterior por posibles ajustes/revisiones anuales del Census Bureau
            if pd.notna(max_month) and max_month <= 3 and max_year - 1 >= 2010:
                a_reprocesar.add(max_year - 1)
        a_reprocesar.add(max_year)
    except Exception as e:
        print(f"⚠️ Error leyendo histórico en {carpeta.upper()} - {flujo.upper()} ({e}). Consultando únicamente {max_year}.")
        a_reprocesar.add(max_year)
        
    if current_year not in anios_existentes:
        a_reprocesar.add(current_year)
        
    return sorted(list(a_reprocesar))

# ==========================================
# EJECUCIÓN PRINCIPAL DEL PIPELINE
# ==========================================
if __name__ == "__main__":
    API_KEY = os.environ.get("CENSUS_API_KEY", "c97f835eb59de83d02f041fc508b0a5a9a6eb298")
    RUTA_SALIDA = Path("data/intermediate")

    # Parámetros correctos para separar el país en la API
    config_socios = {
        "mexico": "2010",
        "total": "-"
    }

    for carpeta, cty_code in config_socios.items():
        carpeta_destino = RUTA_SALIDA / carpeta
        carpeta_destino.mkdir(parents=True, exist_ok=True)
        
        for f in ["imports", "exports"]:
            anios_objetivo = obtener_anios_a_procesar(RUTA_SALIDA, carpeta, f)
            print(f"🔄 Años a procesar para {carpeta.upper()} - {f.upper()}: {anios_objetivo}")
            
            for y in anios_objetivo:
                y_str = str(y)
                print(f"📥 Extrayendo {f.upper()} para {carpeta.upper()} ({y_str})...")
                filename = carpeta_destino / f"census_{f}_{y_str}.parquet"
                
                # 1. Extracción con control de meses fallidos
                df_year, meses_fallidos = get_census_data(y_str, f, API_KEY, cty_code)
                
                if df_year is not None and not df_year.empty:
                    # 2. Transformación en memoria
                    df_limpio = procesar_y_limpiar_datos(df_year, f, y)
                    
                    # 3. Blindaje contra pérdida de datos: si hubo meses fallidos pero existía un archivo previo,
                    # se preservan los meses existentes en lugar de sobreescribir destructivamente con huecos.
                    if meses_fallidos and filename.exists():
                        try:
                            df_prev = pd.read_parquet(filename)
                            # Extraer del archivo previo únicamente los meses que no pudieron ser descargados
                            df_recuperado = df_prev[df_prev['month'].isin(meses_fallidos)]
                            if not df_recuperado.empty:
                                df_limpio = pd.concat([df_limpio, df_recuperado], ignore_index=True)
                                print(f"🛡️ Se preservaron los meses previos {meses_fallidos} para no perder datos históricos.")
                        except Exception as err:
                            print(f"⚠️ No se pudo combinar con el archivo previo: {err}")
                    
                    # 4. Carga atómica (previene archivos a medio escribir si el proceso se detiene)
                    temp_filename = carpeta_destino / f".temp_census_{f}_{y_str}.parquet"
                    df_limpio.to_parquet(temp_filename, index=False, engine='pyarrow', compression='snappy')
                    os.replace(temp_filename, filename)
                    
                    meses_finales = sorted(df_limpio['month'].unique().tolist())
                    print(f"✅ Archivo estructurado y listo: {filename} (Meses: {meses_finales})")
                else:
                    if meses_fallidos and filename.exists():
                        print(f"🛡️ No se sobreescribió {filename} porque falló la conexión en los meses {meses_fallidos}. Se conservan los datos existentes.")
                    else:
                        print(f"⚠️ No se encontraron datos para {carpeta} {f} {y_str}. Omitido.")
                    
    print("🚀 Proceso ETL finalizado.")
