use crate::{
    model::{AlbumRef, Track},
    qr_auth::{self, Control, Event, SignedIn, Stage},
    session::{SavedSession, SessionFile},
    web_audio::{WebAudioClient, WebAudioError},
};
use serde_json::{Value, json};
use std::{
    io,
    sync::{Arc, Mutex, atomic::AtomicBool, mpsc},
    thread,
    time::{Duration, Instant},
};
use zeroize::Zeroizing;

pub type ApiResult = Result<Value, ApiError>;

#[derive(Debug)]
pub struct ApiError(pub u16, pub &'static str);

pub const INTERNAL: ApiError = ApiError(500, "vk_internal_error");
const DISCONNECTED: ApiError = ApiError(401, "vk_login_required");
const UNAVAILABLE: ApiError = ApiError(404, "vk_track_unavailable");
const BUSY: ApiError = ApiError(503, "vk_busy");
const CONFIRM_GRACE: Duration = Duration::from_secs(14);

enum Phase {
    Disconnected,
    Loading,
    Pending {
        url: String,
        expires: Instant,
        prompt: LoginPrompt,
    },
    Connected,
    Expired,
    Failed,
}

#[derive(Clone, Copy)]
enum LoginPrompt {
    Scan,
    Code { incorrect: bool },
    Submitted,
}

struct Job {
    control: Control,
    revision: u64,
}

struct State {
    account: Option<Arc<Mutex<Account>>>,
    name: String,
    job: Option<Job>,
    revision: u64,
    phase: Phase,
}

impl State {
    fn status(&self) -> Value {
        match &self.phase {
            Phase::Disconnected => json!({"state": "disconnected"}),
            Phase::Loading => json!({"state": "loading"}),
            Phase::Pending {
                url,
                expires,
                prompt,
            } => {
                let remaining = expires.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return json!({"state": "expired"});
                }
                let expires_in = remaining.as_secs().max(1);
                match prompt {
                    LoginPrompt::Scan => {
                        json!({"state": "pending", "verification_url": url, "expires_in": expires_in})
                    }
                    LoginPrompt::Code { incorrect } => {
                        json!({"state": "code_required", "expires_in": expires_in, "incorrect_code": incorrect})
                    }
                    LoginPrompt::Submitted => {
                        json!({"state": "code_submitted", "expires_in": expires_in})
                    }
                }
            }
            Phase::Connected => json!({"state": "connected", "account": self.name}),
            Phase::Expired => json!({"state": "expired"}),
            Phase::Failed => json!({"state": "failed"}),
        }
    }

    fn apply_qr_event(&mut self, event: Event) {
        let Event::Ready { url, expires_in } = event else {
            if let Phase::Pending { prompt, .. } = &mut self.phase {
                *prompt = match (event, *prompt) {
                    (Event::Status(Stage::Waiting), _) => LoginPrompt::Scan,
                    (Event::Status(Stage::Scanned | Stage::Confirming), LoginPrompt::Scan) => {
                        LoginPrompt::Code { incorrect: false }
                    }
                    (Event::Status(Stage::Finishing), LoginPrompt::Code { .. }) => {
                        LoginPrompt::Submitted
                    }
                    (Event::CodeResult(Err(error)), LoginPrompt::Submitted) => LoginPrompt::Code {
                        incorrect: error == qr_auth::Error::IncorrectCode,
                    },
                    (_, current) => current,
                };
            }
            return;
        };
        if url.len() >= 512 {
            if let Some(job) = &self.job {
                job.control.cancel();
            }
            return;
        }
        self.phase = Phase::Pending {
            url,
            expires: Instant::now() + Duration::from_secs(expires_in) + CONFIRM_GRACE,
            prompt: LoginPrompt::Scan,
        };
    }

    fn submit_code(&mut self, mut code: Zeroizing<String>) -> ApiResult {
        if code.len() != 6 || !code.bytes().all(|digit| digit.is_ascii_digit()) {
            return Err(ApiError(400, "invalid_code"));
        }
        if let Phase::Pending {
            expires, prompt, ..
        } = &mut self.phase
            && let Some(job) = &self.job
            && Instant::now() < *expires
        {
            match prompt {
                LoginPrompt::Code { .. } => {
                    job.control.submit_code(std::mem::take(&mut *code));
                    *prompt = LoginPrompt::Submitted;
                    return Ok(self.status());
                }
                LoginPrompt::Submitted => return Ok(self.status()),
                LoginPrompt::Scan => {}
            }
        }
        Err(ApiError(409, "vk_code_not_requested"))
    }

    fn cancel(&mut self) {
        if let Some(job) = self.job.take() {
            job.control.cancel();
        }
        self.phase = if self.account.is_some() {
            Phase::Connected
        } else {
            Phase::Disconnected
        };
    }

    fn attach(&mut self, account: Account) {
        let profile = &account.session.profile;
        self.name = format!("{} {}", profile.first_name, profile.last_name)
            .trim()
            .to_owned();
        if self.name.is_empty() {
            self.name = profile.id.to_string();
        }
        self.account = Some(Arc::new(Mutex::new(account)));
        self.phase = Phase::Connected;
    }

    fn active(&self, revision: u64) -> bool {
        self.job
            .as_ref()
            .is_some_and(|job| job.revision == revision)
    }
}

struct Account {
    session: SavedSession,
    client: WebAudioClient,
    verified: bool,
    dirty: bool,
    saved_playlists: Vec<AlbumRef>,
    playlist_page: Option<((i64, i64), Vec<Track>)>,
}

impl Account {
    fn new(session: SavedSession) -> Result<Self, WebAudioError> {
        Ok(Self {
            client: WebAudioClient::new(session.cookies.clone())?,
            session,
            verified: false,
            dirty: false,
            saved_playlists: Vec::new(),
            playlist_page: None,
        })
    }

    fn verify(&mut self) -> Result<(), WebAudioError> {
        if !self.verified {
            self.client.verify_owner(self.session.profile.id)?;
            self.verified = true;
        }
        Ok(())
    }

    fn update_cookies(&mut self, file: &SessionFile) -> io::Result<()> {
        if let Some(cookies) = self.client.take_cookie_update() {
            self.session.cookies = cookies;
            self.dirty = true;
        }
        if self.dirty {
            file.save(&self.session)?;
            self.dirty = false;
        }
        Ok(())
    }

    fn playlists(&mut self, canceled: &AtomicBool) -> Result<Vec<Value>, WebAudioError> {
        self.saved_playlists = self
            .client
            .playlists(self.session.profile.id, canceled)?
            .into_iter()
            .map(|playlist| playlist.album)
            .collect();
        Ok(self
            .saved_playlists
            .iter()
            .map(|album| {
                json!({"id": format!("{}_{}", album.owner_id, album.id),
                    "title": album.title})
            })
            .collect())
    }

    fn library(
        &mut self,
        playlist: Option<(i64, i64)>,
        offset: usize,
        limit: usize,
        query: Option<String>,
        canceled: &AtomicBool,
    ) -> Result<Value, WebAudioError> {
        let owner = self.session.profile.id;
        let (playlists, tracks, next) = if let Some(query) = query {
            let page = self.client.search(owner, &query, offset, canceled)?;
            let mut tracks = page.tracks;
            let next = if tracks.len() > limit {
                tracks.truncate(limit);
                Some(offset + limit)
            } else {
                page.has_more.then_some(page.next_offset)
            };
            (Vec::new(), tracks, next)
        } else if let Some(key) = playlist {
            if offset == 0
                || !self
                    .playlist_page
                    .as_ref()
                    .is_some_and(|page| page.0 == key)
            {
                if !self
                    .saved_playlists
                    .iter()
                    .any(|album| (album.owner_id, album.id) == key)
                {
                    self.playlists(canceled)?;
                }
                let album = self
                    .saved_playlists
                    .iter()
                    .find(|album| (album.owner_id, album.id) == key)
                    .ok_or(WebAudioError::NoAlbum)?;
                let (page, _) = self.client.collection_page(owner, album, canceled)?;
                self.playlist_page = Some((key, page.tracks));
            }
            let data = &self.playlist_page.as_ref().expect("loaded playlist page").1;
            let tracks: Vec<_> = data.iter().skip(offset).take(limit).cloned().collect();
            let end = offset + tracks.len();
            (Vec::new(), tracks, (end < data.len()).then_some(end))
        } else {
            let page = self.client.page_batch(owner, offset, limit)?;
            let end = offset + page.items.len();
            let next = (!page.items.is_empty()
                && page.exhausted != Some(true)
                && page.count.is_none_or(|count| end < count))
            .then_some(end);
            let playlists = if offset == 0 {
                self.playlists(canceled)?
            } else {
                Vec::new()
            };
            (playlists, page.items, next)
        };
        let tracks: Vec<_> = tracks
            .iter()
            .filter(|track| track.unavailable != Some(true))
            .map(track_row)
            .collect();
        Ok(json!({"playlists": playlists, "tracks": tracks, "next": next}))
    }

    fn stream(&self, key: (i64, i64), canceled: &AtomicBool) -> Result<Value, WebAudioError> {
        let track = self
            .client
            .track_metadata(self.session.profile.id, key, canceled)?;
        if track.unavailable == Some(true) {
            return Err(WebAudioError::NoStream);
        }
        let url = self.client.resolve_cached(key, canceled)?;
        let hls = stream_kind(&url).ok_or(WebAudioError::NoStream)?;
        let mut row = track_row(&track);
        row["duration_s"] = json!(track.duration);
        row["cover_url"] = json!(track.cover_url);
        row["hls"] = json!(hls);
        row["url"] = json!(url);
        Ok(row)
    }
}

fn track_row(track: &Track) -> Value {
    json!({"id": format!("{}_{}", track.owner_id, track.id),
           "title": track.title, "artist": track.artist})
}

fn stream_kind(url: &str) -> Option<bool> {
    let parsed = reqwest::Url::parse(url).ok()?;
    let host = parsed.host_str()?;
    if url.len() > 2048
        || parsed.scheme() != "https"
        || parsed.port_or_known_default() != Some(443)
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.fragment().is_some()
        || parsed.query_pairs().any(|(key, _)| {
            key.eq_ignore_ascii_case("access_token") || key.eq_ignore_ascii_case("oauth_token")
        })
    {
        return None;
    }
    // VK также отдаёт MP3 через подписанный адрес OK CDN без расширения.
    if let Some(node) = host.strip_prefix("vd").and_then(|host| host.strip_suffix(".okcdn.ru")) {
        return (!node.is_empty() && node.bytes().all(|byte| byte.is_ascii_digit())
            && url.len() <= 511 && parsed.path() == "/"
            && ["id", "expires", "sig"].iter().all(|name| {
                parsed.query_pairs().any(|(key, value)| key == *name && !value.is_empty())
            }))
        .then_some(false);
    }
    if !host.ends_with(".vkuseraudio.ru") {
        return None;
    }
    let path = parsed.path().to_ascii_lowercase();
    if path.ends_with(".mp3") && url.len() <= 511 {
        Some(false)
    } else if path.ends_with(".m3u8") {
        Some(true)
    } else {
        None
    }
}

pub struct Gateway {
    state: Mutex<State>,
    file: SessionFile,
}

impl Gateway {
    pub fn new(file: SessionFile) -> io::Result<Self> {
        let mut state = State {
            account: None,
            name: String::new(),
            job: None,
            revision: 0,
            phase: Phase::Disconnected,
        };
        if let Some(session) = file.load()? {
            match Account::new(session) {
                Ok(account) => state.attach(account),
                Err(WebAudioError::NoSession) => {
                    file.remove()?;
                    state.phase = Phase::Expired;
                }
                Err(_) => return Err(io::Error::other("Не удалось открыть сессию VK")),
            }
        }
        Ok(Self {
            state: Mutex::new(state),
            file,
        })
    }

    pub fn status(&self) -> ApiResult {
        Ok(self.state.lock().map_err(|_| INTERNAL)?.status())
    }

    pub fn start(self: &Arc<Self>) -> ApiResult {
        let mut state = self.state.lock().map_err(|_| INTERNAL)?;
        if state.account.is_some() || state.job.is_some() {
            return Ok(state.status());
        }
        state.revision = state.revision.wrapping_add(1);
        let revision = state.revision;
        let control = Control::default();
        state.job = Some(Job {
            control: control.clone(),
            revision,
        });
        state.phase = Phase::Loading;
        let gateway = self.clone();
        if thread::Builder::new()
            .name("vk-login".into())
            .spawn(move || gateway.run_login(revision, control))
            .is_err()
        {
            state.job = None;
            state.phase = Phase::Failed;
            return Err(INTERNAL);
        }
        Ok(state.status())
    }

    fn run_login(self: Arc<Self>, revision: u64, control: Control) {
        let (sender, receiver) = mpsc::sync_channel(16);
        let result = thread::scope(|scope| {
            let event_gateway = self.clone();
            scope.spawn(move || {
                while let Ok(event) = receiver.recv() {
                    if let Ok(mut state) = event_gateway.state.lock()
                        && state.active(revision)
                    {
                        state.apply_qr_event(event);
                    }
                }
            });
            let signed_in = qr_auth::start(control.clone(), sender);
            signed_in.and_then(|SignedIn { profile, cookies }| {
                let mut account = Account::new(SavedSession { profile, cookies })
                    .map_err(|_| qr_auth::Error::Finish)?;
                account.verify().map_err(|_| qr_auth::Error::Finish)?;
                if let Some(cookies) = account.client.take_cookie_update() {
                    account.session.cookies = cookies;
                }
                Ok(account)
            })
        });
        self.finish(revision, result);
    }

    fn finish(&self, revision: u64, result: Result<Account, qr_auth::Error>) {
        let Ok(mut state) = self.state.lock() else {
            return;
        };
        if !state.active(revision) {
            return;
        }
        state.job = None;
        match result {
            Ok(account) if self.file.save(&account.session).is_ok() => state.attach(account),
            Err(qr_auth::Error::Expired) => state.phase = Phase::Expired,
            Err(error) => {
                eprintln!("Вход VK завершился ошибкой: {error:?}");
                state.phase = Phase::Failed;
            }
            Ok(_) => state.phase = Phase::Failed,
        }
    }

    pub fn cancel(&self) -> ApiResult {
        let mut state = self.state.lock().map_err(|_| INTERNAL)?;
        state.cancel();
        Ok(state.status())
    }

    pub fn submit_code(&self, code: Zeroizing<String>) -> ApiResult {
        self.state.lock().map_err(|_| INTERNAL)?.submit_code(code)
    }

    pub fn logout(&self) -> ApiResult {
        let mut state = self.state.lock().map_err(|_| INTERNAL)?;
        self.file.remove().map_err(|_| INTERNAL)?;
        state.account = None;
        state.name.clear();
        state.cancel();
        Ok(state.status())
    }

    fn read_account(
        &self,
        read: impl FnOnce(&mut Account, &AtomicBool) -> Result<Value, WebAudioError>,
    ) -> ApiResult {
        let active = self
            .state
            .lock()
            .map_err(|_| INTERNAL)?
            .account
            .clone()
            .ok_or(DISCONNECTED)?;
        let mut account = active.try_lock().map_err(|_| BUSY)?;
        let result = account
            .verify()
            .and_then(|_| read(&mut account, &AtomicBool::new(false)));
        let result = result.map_err(|error| {
            account
                .client
                .confirm_expired(account.session.profile.id, error)
        });
        let mut state = self.state.lock().map_err(|_| INTERNAL)?;
        if !state
            .account
            .as_ref()
            .is_some_and(|current| Arc::ptr_eq(current, &active))
        {
            return Err(DISCONNECTED);
        }
        match result {
            Err(
                WebAudioError::Expired | WebAudioError::NoSession | WebAudioError::WrongAccount,
            ) => {
                self.file.remove().map_err(|_| INTERNAL)?;
                state.account = None;
                state.name.clear();
                state.phase = Phase::Expired;
                Err(DISCONNECTED)
            }
            result => {
                account.update_cookies(&self.file).map_err(|_| INTERNAL)?;
                result.map_err(|error| match error {
                    WebAudioError::NoAlbum => ApiError(404, "playlist_not_found"),
                    WebAudioError::NoStream => UNAVAILABLE,
                    WebAudioError::Timeout => ApiError(504, "vk_timed_out"),
                    _ => ApiError(502, "vk_request_failed"),
                })
            }
        }
    }

    pub fn library(
        &self,
        playlist: Option<(i64, i64)>,
        offset: usize,
        limit: usize,
        query: Option<String>,
    ) -> ApiResult {
        self.read_account(|account, canceled| {
            account.library(playlist, offset, limit, query, canceled)
        })
    }

    pub fn stream(&self, key: (i64, i64)) -> ApiResult {
        self.read_account(|account, canceled| account.stream(key, canceled))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_login() -> State {
        let mut state = State {
            account: None,
            name: String::new(),
            job: Some(Job {
                control: Control::default(),
                revision: 1,
            }),
            revision: 1,
            phase: Phase::Loading,
        };
        state.apply_qr_event(Event::Ready {
            url: "https://qr.vk.ru/ca?q=synthetic-code".into(),
            expires_in: 30,
        });
        state
    }

    #[test]
    fn mobile_scan_exposes_code_prompt_and_wrong_code_can_be_retried() {
        let mut state = test_login();
        let sample = || Zeroizing::new("012345".into());
        assert_eq!(state.status()["state"], "pending");
        assert_eq!(state.submit_code(sample()).unwrap_err().0, 409);

        state.apply_qr_event(Event::Status(Stage::Scanned));
        let required = state.status();
        assert_eq!(required["state"], "code_required");
        assert_eq!(required["incorrect_code"], false);
        assert!(required["expires_in"].as_u64().unwrap() > 0);
        assert!(required.get("verification_url").is_none());
        assert_eq!(
            state
                .submit_code(Zeroizing::new("12345".into()))
                .unwrap_err()
                .0,
            400
        );
        assert_eq!(
            state
                .submit_code(Zeroizing::new("12345x".into()))
                .unwrap_err()
                .0,
            400
        );

        let submitted = state.submit_code(sample()).unwrap();
        assert_eq!(submitted["state"], "code_submitted");
        assert!(submitted.get("code").is_none());
        assert_eq!(
            state.submit_code(sample()).unwrap()["state"],
            "code_submitted"
        );
        state.apply_qr_event(Event::Status(Stage::Confirming));
        assert_eq!(state.status()["state"], "code_submitted");

        state.apply_qr_event(Event::CodeResult(Err(qr_auth::Error::IncorrectCode)));
        assert_eq!(state.status()["state"], "code_required");
        assert_eq!(state.status()["incorrect_code"], true);
        assert_eq!(
            state.submit_code(sample()).unwrap()["state"],
            "code_submitted"
        );
        state.apply_qr_event(Event::CodeResult(Ok(())));
        state.apply_qr_event(Event::Status(Stage::Finishing));
        assert_eq!(state.status()["state"], "code_submitted");
    }

    #[test]
    fn expired_and_canceled_attempts_reject_submissions() {
        let mut state = test_login();
        state.apply_qr_event(Event::Status(Stage::Confirming));
        let Phase::Pending { expires, .. } = &mut state.phase else {
            panic!("expected pending login");
        };
        *expires = Instant::now();
        assert_eq!(state.status()["state"], "expired");
        let sample = || Zeroizing::new("012345".into());
        assert_eq!(state.submit_code(sample()).unwrap_err().0, 409);
        state.cancel();
        assert_eq!(state.status()["state"], "disconnected");
        assert_eq!(state.submit_code(sample()).unwrap_err().0, 409);
    }

    #[test]
    fn only_approved_audio_urls_are_returned() {
        assert_eq!(
            stream_kind("https://a.vkuseraudio.ru/a/index.m3u8"),
            Some(true)
        );
        assert_eq!(
            stream_kind("https://a.vkuseraudio.ru/a.mp3?ttl=100"),
            Some(false)
        );
        assert_eq!(
            stream_kind("https://vd742.okcdn.ru/?id=123&expires=456&sig=sample"),
            Some(false)
        );
        for invalid in [
            "https://vkuseraudio.ru.attacker.example/index.m3u8",
            "https://user@a.vkuseraudio.ru/a.mp3",
            "https://a.vkuseraudio.ru/a.mp3?%61ccess_token=removed",
            "https://a.vkuseraudio.ru/a.jpg",
            "https://vd742.okcdn.ru.evil.test/?id=123&expires=456&sig=sample",
            "https://vdx.okcdn.ru/?id=123&expires=456&sig=sample",
            "https://vd742.okcdn.ru/sub?id=123&expires=456&sig=sample",
            "https://vd742.okcdn.ru/?id=123&expires=456",
            "https://vd742.okcdn.ru/?id=123&expires=456&sig=sample&oauth_token=removed",
            "http://vd742.okcdn.ru/?id=123&expires=456&sig=sample",
        ] {
            assert_eq!(stream_kind(invalid), None);
        }
    }

    #[test]
    fn canceled_attempt_cannot_be_finished() {
        let path = tempfile::tempdir().unwrap();
        let session = path.path().join("private").join("session.json");
        let gateway = Gateway::new(SessionFile::new(session).unwrap()).unwrap();
        {
            let mut state = gateway.state.lock().unwrap();
            state.job = Some(Job {
                control: Control::default(),
                revision: 1,
            });
            state.phase = Phase::Loading;
        }
        gateway.cancel().unwrap();
        gateway.finish(1, Err(qr_auth::Error::Expired));
        assert_eq!(gateway.status().unwrap()["state"], "disconnected");
    }
}
