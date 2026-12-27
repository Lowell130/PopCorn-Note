# app/routes/tmdb.py
from fastapi import APIRouter, HTTPException, Query, Depends
from app.config import settings
from app.dependencies import get_current_user
import httpx
import asyncio
from time import monotonic
from app.db import db
import re
from typing import Optional

router = APIRouter(prefix="/tmdb", tags=["TMDb"])
BASE = "https://api.themoviedb.org/3"

def safe_release_year(date_str: Optional[str]) -> Optional[int]:
    if not date_str or not isinstance(date_str, str):
        return None
    match = re.match(r"^\d{4}", date_str.strip())
    if match:
        try:
            return int(match.group(0))
        except ValueError:
            pass
    return None

def ensure_api_key():
    if not settings.TMDB_API_KEY:
        raise HTTPException(status_code=500, detail="TMDb API key non configurata")

_catalog_lock = asyncio.Lock()
_catalog_ids = None
_catalog_expiry = 0


async def italian_movies():
    """Cache per processo. Riprova dopo un minuto se il catalogo è irraggiungibile."""
    global _catalog_ids, _catalog_expiry
    async with _catalog_lock:
        if monotonic() < _catalog_expiry:
            return _catalog_ids
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                response = await client.get("https://vixsrc.to/api/list/movie?lang=it")
                response.raise_for_status()
                ids = {int(row["tmdb_id"]) for row in response.json()
                       if isinstance(row, dict) and str(row.get("tmdb_id")).isdigit()}
                if not ids:
                    raise ValueError("Catalogo vuoto")
        except (httpx.HTTPError, ValueError, TypeError):
            _catalog_ids = None
            _catalog_expiry = monotonic() + 60
        else:
            _catalog_ids = ids
            _catalog_expiry = monotonic() + 3600
        return _catalog_ids


async def annotate_movies(results, user):
    if not results:
        return
    query = {"user_id": str(user["_id"]), "kind": {"$in": ["movie", None]},
             "tmdb_id": {"$in": [r["id"] for r in results]}}
    catalog, library = await asyncio.gather(
        italian_movies(), db["movies"].distinct("tmdb_id", query)
    )
    owned = set(library)
    for row in results:
        row["in_library"] = row["id"] in owned
        row["available"] = None if catalog is None else row["id"] in catalog


async def person_request(client, path, **params):
    try:
        response = await client.get(f"{BASE}/{path}", params={
            "api_key": settings.TMDB_API_KEY, "language": "it-IT", **params
        })
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Ricerca persone TMDB non disponibile. Riprova.") from None


@router.get("/people")
async def search_people(q: str = Query(..., min_length=2, max_length=100),
                        user=Depends(get_current_user)):
    ensure_api_key()
    async with httpx.AsyncClient(timeout=12) as client:
        data = await person_request(client, "search/person", query=q.strip(), include_adult="false")
    return [{"id": p["id"], "name": p["name"],
             "photo": "https://image.tmdb.org/t/p/w92" + p["profile_path"] if p.get("profile_path") else None,
             "known": [m.get("title") or m.get("name") for m in p.get("known_for", [])[:3]]}
            for p in data["results"] if not p.get("adult")]


def movie_credits(data, directing):
    movies = {}
    for film in data.get("crew" if directing else "cast", []):
        if directing and film.get("job") != "Director":
            continue
        if film.get("adult") or not film.get("id") or not film.get("title"):
            continue
        movies[film["id"]] = film
    return movies


@router.get("/filmography")
async def filmography(actors: str = Query("", pattern=r"^([1-9][0-9]{0,9}(,[1-9][0-9]{0,9}){0,3})?$"),
                      director: Optional[int] = Query(None, ge=1), user=Depends(get_current_user)):
    ensure_api_key()
    roles = [(int(i), False) for i in actors.split(",") if i]
    if director:
        roles.append((director, True))
    if not roles:
        raise HTTPException(422, "Seleziona almeno una persona")
    ids = list(dict.fromkeys(i for i, _ in roles))
    async with httpx.AsyncClient(timeout=15) as client:
        responses = await asyncio.gather(*(
            person_request(client, f"person/{i}/movie_credits") for i in ids
        ))
    credits = dict(zip(ids, responses))
    lists = [movie_credits(credits[i], directing) for i, directing in roles]
    common = set.intersection(*(set(group) for group in lists))
    results = [movie_result(film, "movie") for i, film in lists[0].items() if i in common]
    await annotate_movies(results, user)
    return results


def movie_result(item, kind):
    date = item.get("release_date" if kind == "movie" else "first_air_date")
    return {
        "id": item["id"], "tmdb_id": item["id"], "kind": kind,
        "title": item.get("title" if kind == "movie" else "name"),
        "release_date": date, "release_year": safe_release_year(date),
        "poster_url": "https://image.tmdb.org/t/p/w92" + item["poster_path"] if item.get("poster_path") else None,
        "overview": item.get("overview"), "vote_average": item.get("vote_average"),
        "popularity": item.get("popularity"), "director": None,
    }


# -------------------------
# SEARCH (film o serie)
# -------------------------
@router.get("/search")
async def tmdb_search(
    q: str = Query(..., min_length=1),
    type: str = Query("movie", pattern="^(movie|tv)$"),
    page: int = Query(1, ge=1, le=50),
    availability: bool = False,
    user=Depends(get_current_user)
):
    """
    Ricerca TMDb con paginazione:
    - page / total_pages
    - per ciascun item: poster_url (w92), overview, release_year, vote_average, director/showrunner (None)
    """
    ensure_api_key()

    search_endpoint = f"{BASE}/search/{type}"
    params = {
        "api_key": settings.TMDB_API_KEY,
        "query": q,
        "language": "it-IT",
        "include_adult": "false",
        "page": page,
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(search_endpoint, params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        data = r.json()

    results = [movie_result(item, type) for item in data.get("results", []) if item.get("id")]
    if availability and type == "movie":
        await annotate_movies(results, user)
    return {
        "page": data.get("page", 1),
        "total_pages": data.get("total_pages", 1),
        "results": results,
    }
# -------------------------
# DETAILS FILM
# -------------------------
@router.get("/details/{tmdb_id}")
async def tmdb_details(tmdb_id: int, user=Depends(get_current_user)):
    ensure_api_key()
    params = {
        "api_key": settings.TMDB_API_KEY,
        "language": "it-IT",
        "append_to_response": "credits,external_ids",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(f"{BASE}/movie/{tmdb_id}", params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        d = r.json()

    director = None
    cast_list = []
    try:
        crew = d.get("credits", {}).get("crew", []) or []
        director = next((c.get("name") for c in crew if c.get("job") == "Director"), None)
        cast_list = [c.get("name") for c in (d.get("credits", {}).get("cast") or [])[:5] if c.get("name")]
    except Exception:
        pass

    poster_url = f"https://image.tmdb.org/t/p/w500{d['poster_path']}" if d.get("poster_path") else None
    release_date = d.get("release_date")
    release_year = safe_release_year(release_date)

    genres = d.get("genres", [])
    tags = [g.get("name").lower() for g in genres if g.get("name")]

    return {
        "kind": "movie",
        "tmdb_id": d.get("id"),
        "title": d.get("title"),
        "release_date": release_date,
        "release_year": release_year,
        "poster_url": poster_url,
        "overview": d.get("overview") or None,
        "runtime": d.get("runtime"),
        "director": director,
        "cast": cast_list,
        "vote_average": d.get("vote_average"),
        "tags": tags,
    }

# -------------------------
# DETAILS SERIE TV
# -------------------------
@router.get("/tv/{tmdb_id}")
async def tmdb_tv_details(tmdb_id: int, user=Depends(get_current_user)):
    ensure_api_key()
    params = {
        "api_key": settings.TMDB_API_KEY,
        "language": "it-IT",
        "append_to_response": "credits",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(f"{BASE}/tv/{tmdb_id}", params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        d = r.json()

    poster_url = f"https://image.tmdb.org/t/p/w500{d['poster_path']}" if d.get("poster_path") else None
    first_air_date = d.get("first_air_date")
    release_year = safe_release_year(first_air_date)

    # “director”: per le serie uso il primo "created_by" (showrunner) se presente
    director = None
    created_by = d.get("created_by") or []
    if created_by:
        director = created_by[0].get("name")

    cast_list = []
    try:
        cast_list = [c.get("name") for c in (d.get("credits", {}).get("cast") or [])[:5] if c.get("name")]
    except Exception:
        pass

    # runtime: media del primo valore in episode_run_time, se esiste
    runtime = None
    er = d.get("episode_run_time") or []
    if er:
        runtime = er[0]

    genres = d.get("genres", [])
    tags = [g.get("name").lower() for g in genres if g.get("name")]

    return {
        "kind": "tv",
        "tmdb_id": d.get("id"),
        # normalizzo su "title"/"release_date" come per i film
        "title": d.get("name"),
        "release_date": first_air_date,
        "release_year": release_year,
        "poster_url": poster_url,
        "overview": d.get("overview") or None,
        "runtime": runtime,
        "director": director,
        "cast": cast_list,
        # opzionale: info stagioni (conteggio)
        "number_of_seasons": d.get("number_of_seasons"),
         "vote_average": d.get("vote_average"),
         "tags": tags,
    }

# -------------------------
# STAGIONI: lista
# -------------------------
@router.get("/tv/{tmdb_id}/seasons")
async def tmdb_tv_seasons(tmdb_id: int, user=Depends(get_current_user)):
    ensure_api_key()
    params = {
        "api_key": settings.TMDB_API_KEY,
        "language": "it-IT",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(f"{BASE}/tv/{tmdb_id}", params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        d = r.json()

    seasons = []
    for s in d.get("seasons") or []:
        if s.get("season_number") is None:
            continue
        seasons.append({
            "season_number": s.get("season_number"),
            "name": s.get("name"),
            "episode_count": s.get("episode_count"),
        })
    # ordino per season_number
    seasons.sort(key=lambda x: x["season_number"])
    return seasons

# -------------------------
# EPISODI di una stagione
# -------------------------
@router.get("/tv/{tmdb_id}/season/{season_number}")
async def tmdb_tv_episodes(tmdb_id: int, season_number: int, user=Depends(get_current_user)):
    ensure_api_key()
    params = {
        "api_key": settings.TMDB_API_KEY,
        "language": "it-IT",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(f"{BASE}/tv/{tmdb_id}/season/{season_number}", params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        d = r.json()

    eps = []
    for e in d.get("episodes") or []:
        if e.get("episode_number") is None:
            continue
        eps.append({
            "episode_number": e.get("episode_number"),
            "name": e.get("name"),
        })
    eps.sort(key=lambda x: x["episode_number"])
    return eps


# --- TRENDING / POPOLARI -----------------------------------------
MAX_TMDB_PAGES = 1000

@router.get("/trending")
async def tmdb_trending(
    media: str = Query("all", pattern="^(all|movie|tv)$"),
    window: str = Query("day", pattern="^(day|week)$"),
    language: str = Query("it-IT"),
    page: int = Query(1, ge=1, le=MAX_TMDB_PAGES),
    user=Depends(get_current_user)
):
    """
    Trending TMDb: /trending/{media}/{window}
    media: all|movie|tv
    window: day|week
    """
    ensure_api_key()
    url = f"{BASE}/trending/{media}/{window}"
    params = {"api_key": settings.TMDB_API_KEY, "language": language, "page": page}

    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(url, params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="TMDb upstream error")
        data = r.json()

    base_img = "https://image.tmdb.org/t/p/w500"
    
    # 1. Raccolgo i risultati grezzi
    raw_results = data.get("results", [])
    
    # 2. Estraggo gli ID TMDB per fare una query al DB locale
    tmdb_ids = [m.get("id") for m in raw_results if m.get("id")]
    
    # 3. Mappa tmdb_id -> local_id per l'utente corrente
    existing_map = {}
    if tmdb_ids:
        # Cerco nel DB i film/serie che scemano con questi tmdb_id e appartengono all'utente
        cursor = db["movies"].find({
            "user_id": str(user["_id"]),
            "tmdb_id": {"$in": tmdb_ids}
        }, projection={"_id": 1, "tmdb_id": 1})
        
        async for doc in cursor:
            # doc["_id"] è ObjectId, lo converto a stringa
            t_id = doc.get("tmdb_id")
            if t_id:
                existing_map[t_id] = str(doc["_id"])

    items = []
    for m in raw_results:
        mtype = m.get("media_type") or ("movie" if "title" in m else "tv")
        title = m.get("title") or m.get("name")
        release_date = m.get("release_date") or m.get("first_air_date")
        t_id = m.get("id")
        
        items.append({
            "id": t_id,
            "kind": "movie" if mtype == "movie" else ("tv" if mtype == "tv" else None),
            "title": title,
            "release_date": release_date,
            "release_year": safe_release_year(release_date),
            "poster_url": f"{base_img}{m['poster_path']}" if m.get("poster_path") else None,
            "overview": m.get("overview") or None,
            "vote_average": m.get("vote_average"),
            "vote_count": m.get("vote_count"),
            "popularity": m.get("popularity"),
            "tmdb_id": t_id,
            "local_id": existing_map.get(t_id)  # <--- Ecco il campo popolato se esiste
        })

    return {
        "page": data.get("page", 1),
        "total_pages": min(data.get("total_pages", 1), MAX_TMDB_PAGES),
        "results": items,
    }


@router.get("/popular")
async def tmdb_popular(
    media: str = Query("movie", pattern="^(movie|tv)$"),
    language: str = Query("it-IT"),
    page: int = Query(1, ge=1, le=MAX_TMDB_PAGES),
    user=Depends(get_current_user)
):
    """
    Popolari TMDb: /movie/popular o /tv/popular
    """
    ensure_api_key()
    url = f"{BASE}/{media}/popular"
    params = {"api_key": settings.TMDB_API_KEY, "language": language, "page": page}

    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(url, params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="TMDb upstream error")
        data = r.json()

    base_img = "https://image.tmdb.org/t/p/w500"
    items = []
    for m in data.get("results", []):
        title = m.get("title") or m.get("name")
        release_date = m.get("release_date") or m.get("first_air_date")
        items.append({
            "id": m.get("id"),
            "kind": "movie" if media == "movie" else "tv",
            "title": title,
            "release_date": release_date,
            "release_year": safe_release_year(release_date),
            "poster_url": f"{base_img}{m['poster_path']}" if m.get("poster_path") else None,
            "overview": m.get("overview") or None,
            "vote_average": m.get("vote_average"),
            "vote_count": m.get("vote_count"),
            "popularity": m.get("popularity"),
            "tmdb_id": m.get("id"),
        })

    return {
        "page": data.get("page", 1),
        "total_pages": min(data.get("total_pages", 1), MAX_TMDB_PAGES),
        "results": items,
    }


# --- RECOMMENDATIONS / SIMILAR -----------------------------------

@router.get("/movie/{tmdb_id}/recommendations")
async def movie_recommendations(
    tmdb_id: int,
    language: str = Query("it-IT"),
    page: int = Query(1, ge=1, le=MAX_TMDB_PAGES),
    user=Depends(get_current_user)
):
    ensure_api_key()
    url = f"{BASE}/movie/{tmdb_id}/recommendations"
    params = {"api_key": settings.TMDB_API_KEY, "language": language, "page": page}

    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(url, params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="TMDb upstream error")
        data = r.json()

    base_img = "https://image.tmdb.org/t/p/w500"
    raw_results = data.get("results", [])

    # Enrich with local_id
    tmdb_ids = [m.get("id") for m in raw_results if m.get("id")]
    existing_map = {}
    if tmdb_ids:
        cursor = db["movies"].find({
            "user_id": str(user["_id"]),
            "tmdb_id": {"$in": tmdb_ids}
        }, projection={"_id": 1, "tmdb_id": 1})
        async for doc in cursor:
            t_id = doc.get("tmdb_id")
            if t_id:
                existing_map[t_id] = str(doc["_id"])

    items = []
    for m in raw_results:
        title = m.get("title")
        release_date = m.get("release_date")
        t_id = m.get("id")
        items.append({
            "id": t_id,
            "kind": "movie",
            "title": title,
            "release_date": release_date,
            "release_year": safe_release_year(release_date),
            "poster_url": f"{base_img}{m['poster_path']}" if m.get("poster_path") else None,
            "overview": m.get("overview") or None,
            "vote_average": m.get("vote_average"),
            "tmdb_id": t_id,
            "local_id": existing_map.get(t_id)
        })

    return {
        "page": data.get("page", 1),
        "total_pages": min(data.get("total_pages", 1), MAX_TMDB_PAGES),
        "results": items,
    }


@router.get("/tv/{tmdb_id}/recommendations")
async def tv_recommendations(
    tmdb_id: int,
    language: str = Query("it-IT"),
    page: int = Query(1, ge=1, le=MAX_TMDB_PAGES),
    user=Depends(get_current_user)
):
    ensure_api_key()
    url = f"{BASE}/tv/{tmdb_id}/recommendations"
    params = {"api_key": settings.TMDB_API_KEY, "language": language, "page": page}

    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(url, params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="TMDb upstream error")
        data = r.json()

    base_img = "https://image.tmdb.org/t/p/w500"
    raw_results = data.get("results", [])

    # Enrich with local_id
    tmdb_ids = [m.get("id") for m in raw_results if m.get("id")]
    existing_map = {}
    if tmdb_ids:
        cursor = db["movies"].find({
            "user_id": str(user["_id"]),
            "tmdb_id": {"$in": tmdb_ids}
        }, projection={"_id": 1, "tmdb_id": 1})
        async for doc in cursor:
            t_id = doc.get("tmdb_id")
            if t_id:
                existing_map[t_id] = str(doc["_id"])

    items = []
    for m in raw_results:
        title = m.get("name")
        first_air = m.get("first_air_date")
        t_id = m.get("id")
        items.append({
            "id": t_id,
            "kind": "tv",
            "title": title,
            "release_date": first_air,
            "release_year": safe_release_year(first_air),
            "poster_url": f"{base_img}{m['poster_path']}" if m.get("poster_path") else None,
            "overview": m.get("overview") or None,
            "vote_average": m.get("vote_average"),
            "tmdb_id": t_id,
            "local_id": existing_map.get(t_id)
        })

    return {
        "page": data.get("page", 1),
        "total_pages": min(data.get("total_pages", 1), MAX_TMDB_PAGES),
        "results": items,
    }
