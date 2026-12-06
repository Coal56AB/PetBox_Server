// Эти модули сохраняют протоколы и разбор ответов VK Fast. Публичный API
// сервиса определяют модули gateway и session.
#[path = "upstream/app_paths.rs"]
#[allow(dead_code)]
mod app_paths;
#[path = "upstream/artist_catalog.rs"]
#[allow(dead_code)]
mod artist_catalog;
#[path = "upstream/artist_releases.rs"]
#[allow(dead_code)]
mod artist_releases;
#[path = "upstream/audio_upload.rs"]
#[allow(dead_code)]
mod audio_upload;
#[path = "upstream/chrome_http.rs"]
#[allow(dead_code)]
mod chrome_http;
#[path = "upstream/client_platform.rs"]
mod client_platform;
#[path = "upstream/diagnostics.rs"]
#[allow(dead_code)]
mod diagnostics;
mod gateway;
#[path = "upstream/i18n.rs"]
#[allow(dead_code)]
mod i18n;
#[path = "upstream/library_cache.rs"]
#[allow(dead_code)]
mod library_cache;
#[path = "upstream/model.rs"]
#[allow(dead_code)]
mod model;
#[path = "upstream/qr_auth.rs"]
#[allow(dead_code)]
mod qr_auth;
mod session;
#[path = "upstream/vk_pace.rs"]
mod vk_pace;
#[path = "upstream/web_audio.rs"]
#[allow(dead_code, unused_imports)]
mod web_audio;
#[path = "upstream/web_session.rs"]
mod web_session;

use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Query, Request, State, rejection::JsonRejection},
    http::{StatusCode, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use gateway::{ApiError, ApiResult, Gateway, INTERNAL};
use serde::Deserialize;
use serde_json::{Value, json};
use session::SessionFile;
use std::{env, io, net::Ipv4Addr, path::PathBuf, sync::Arc};
use subtle::ConstantTimeEq;
use zeroize::Zeroizing;

const DEFAULT_PORT: u16 = 9446;

#[derive(Clone)]
struct App {
    gateway: Arc<Gateway>,
    expected_auth: Arc<Zeroizing<String>>,
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let status = StatusCode::from_u16(self.0).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
        (status, Json(json!({"error": self.1}))).into_response()
    }
}

async fn authorize(State(app): State<App>, request: Request, next: Next) -> Response {
    let token = request
        .headers()
        .get(header::AUTHORIZATION)
        .map_or(&[][..], |value| value.as_bytes());
    if !bool::from(token.ct_eq(app.expected_auth.as_bytes())) {
        return ApiError(401, "unauthorized").into_response();
    }
    let mut response = next.run(request).await;
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        header::HeaderValue::from_static("no-store"),
    );
    response
}

type JsonResult = Result<Json<Value>, ApiError>;

async fn blocking(operation: impl FnOnce() -> ApiResult + Send + 'static) -> JsonResult {
    tokio::task::spawn_blocking(operation)
        .await
        .map_err(|_| INTERNAL)?
        .map(Json)
}

async fn login_start(State(app): State<App>) -> JsonResult {
    blocking(move || app.gateway.start()).await
}

async fn login_status(State(app): State<App>) -> JsonResult {
    blocking(move || app.gateway.status()).await
}

async fn login_cancel(State(app): State<App>) -> JsonResult {
    blocking(move || app.gateway.cancel()).await
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LoginCode {
    code: String,
}

async fn login_code(
    State(app): State<App>,
    request: Result<Json<LoginCode>, JsonRejection>,
) -> JsonResult {
    let Json(input) = request.map_err(|_| ApiError(400, "invalid_code"))?;
    let code = Zeroizing::new(input.code);
    blocking(move || app.gateway.submit_code(code)).await
}

async fn logout(State(app): State<App>) -> JsonResult {
    blocking(move || app.gateway.logout()).await
}

fn pair(raw: &str) -> Option<(i64, i64)> {
    let (own, id) = raw.split_once('_')?;
    let owner = own.parse::<i64>().ok()?;
    let id = id.parse::<i64>().ok()?;
    (owner != 0 && id > 0 && raw == format!("{owner}_{id}")).then_some((owner, id))
}

#[derive(Deserialize)]
struct LibraryQuery {
    playlist: Option<String>,
    #[serde(default)]
    offset: usize,
    limit: usize,
    query: Option<String>,
}

async fn library(State(app): State<App>, Query(args): Query<LibraryQuery>) -> JsonResult {
    let bad_query = ApiError(400, "invalid_query");
    let playlist = match args.playlist.as_deref() {
        Some(raw) if !raw.is_empty() => Some(pair(raw).ok_or(ApiError(400, "invalid_query"))?),
        _ => None,
    };
    let query = args.query.filter(|value| !value.trim().is_empty());
    if !(1..=100).contains(&args.limit)
        || args.offset > 50_000
        || query
            .as_ref()
            .is_some_and(|text| text.len() > 512 || playlist.is_some())
    {
        return Err(bad_query);
    }
    blocking(move || {
        app.gateway
            .library(playlist, args.offset, args.limit, query)
    })
    .await
}

#[derive(Deserialize)]
struct StreamQuery {
    track_id: String,
}

async fn stream(State(app): State<App>, Query(args): Query<StreamQuery>) -> JsonResult {
    let key = pair(&args.track_id).ok_or(ApiError(400, "invalid_track"))?;
    blocking(move || app.gateway.stream(key)).await
}

fn router(app: App) -> Router {
    Router::new()
        .route("/login/start", post(login_start))
        .route("/login/status", get(login_status))
        .route("/login/cancel", post(login_cancel))
        .route(
            "/login/code",
            post(login_code).layer(DefaultBodyLimit::max(128)),
        )
        .route("/logout", post(logout))
        .route("/library", get(library))
        .route("/stream", get(stream))
        .layer(middleware::from_fn_with_state(app.clone(), authorize))
        .with_state(app)
}

#[tokio::main]
async fn main() -> io::Result<()> {
    let token = Zeroizing::new(
        env::var("PETBOX_VKAPI_TOKEN").map_err(|_| io::Error::other("Нужен PETBOX_VKAPI_TOKEN"))?,
    );
    if token.len() < 32 || token.len() > 256 || !token.bytes().all(|byte| byte.is_ascii_graphic()) {
        return Err(io::Error::other("Некорректный PETBOX_VKAPI_TOKEN"));
    }
    let session = PathBuf::from(
        env::var_os("PETBOX_VKAPI_SESSION")
            .ok_or_else(|| io::Error::other("Нужен PETBOX_VKAPI_SESSION"))?,
    );
    let port = env::var("PETBOX_VKAPI_PORT")
        .map_or(Ok(DEFAULT_PORT), |value| value.parse::<u16>())
        .map_err(|_| io::Error::other("Некорректный PETBOX_VKAPI_PORT"))?;
    if port == 0 {
        return Err(io::Error::other("Некорректный PETBOX_VKAPI_PORT"));
    }
    let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, port)).await?;
    let app = App {
        gateway: Arc::new(Gateway::new(SessionFile::new(session)?)?),
        expected_auth: Arc::new(Zeroizing::new(format!("Bearer {}", token.as_str()))),
    };
    drop(token);
    println!("VKAPI слушает 127.0.0.1:{port}");
    axum::serve(listener, router(app)).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identity_uses_canonical_signed_owner_and_positive_item() {
        assert_eq!(pair("-129_3"), Some((-129, 3)));
        assert_eq!(pair("129_3"), Some((129, 3)));
        for invalid in ["1", "0_3", "12_0", "12_-3", "+12_3", "12_003", "12_3_45"] {
            assert_eq!(pair(invalid), None);
        }
    }
}
