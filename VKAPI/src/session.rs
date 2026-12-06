use crate::{model::Profile, web_session::SessionCookie};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File},
    io::{self, Read},
    path::{Path, PathBuf},
};
use zeroize::Zeroizing;

const MAX_FILE_BYTES: u64 = 256 * 1024;

#[derive(Deserialize, Serialize)]
pub struct SavedSession {
    pub profile: Profile,
    pub cookies: Vec<SessionCookie>,
}

pub struct SessionFile(PathBuf);

impl SessionFile {
    pub fn new(path: PathBuf) -> io::Result<Self> {
        if !path.is_absolute() || path.file_name().is_none() {
            return Err(io::Error::other("Нужен абсолютный путь к файлу сессии VK"));
        }
        let parent = path.parent().expect("path has filename");
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(parent)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if fs::metadata(parent)?.permissions().mode() & 0o077 != 0 {
                return Err(io::Error::other(
                    "Каталог сессии VK доступен другим пользователям",
                ));
            }
        }
        Ok(Self(path))
    }

    pub fn load(&self) -> io::Result<Option<SavedSession>> {
        match fs::symlink_metadata(&self.0) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error),
            Ok(metadata) if !metadata.is_file() || metadata.len() > MAX_FILE_BYTES => {
                return Err(io::Error::other("Некорректный файл сессии VK"));
            }
            Ok(metadata) => {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    if metadata.permissions().mode() & 0o077 != 0 {
                        return Err(io::Error::other("Сессия VK доступна другим пользователям"));
                    }
                }
                #[cfg(not(unix))]
                let _ = metadata;
            }
        }
        let mut bytes = Zeroizing::new(Vec::new());
        File::open(&self.0)?
            .take(MAX_FILE_BYTES + 1)
            .read_to_end(&mut bytes)?;
        if bytes.len() as u64 > MAX_FILE_BYTES {
            return Err(io::Error::other("Слишком большой файл сессии VK"));
        }
        let session: SavedSession = serde_json::from_slice(&bytes)?;
        if session.profile.id <= 0 || !session.cookies.iter().all(SessionCookie::is_valid) {
            return Err(io::Error::other("Некорректные данные сессии VK"));
        }
        Ok(Some(session))
    }

    pub fn save(&self, session: &SavedSession) -> io::Result<()> {
        let parent = self.0.parent().unwrap_or_else(|| Path::new("."));
        let mut file = tempfile::NamedTempFile::new_in(parent)?;
        serde_json::to_writer(&mut file, session)?;
        if file.as_file().metadata()?.len() > MAX_FILE_BYTES {
            return Err(io::Error::other("Слишком большой файл сессии VK"));
        }
        file.as_file().sync_all()?;
        file.persist(&self.0)?;
        Ok(())
    }

    pub fn remove(&self) -> io::Result<()> {
        match fs::remove_file(&self.0) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            result => result,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn session_is_replaced_and_removed_atomically() {
        let directory = tempfile::tempdir().unwrap();
        let file = SessionFile::new(directory.path().join("private/session.json")).unwrap();
        assert!(file.load().unwrap().is_none());
        let mut session = SavedSession {
            profile: Profile {
                id: 21,
                first_name: "Тест".into(),
                last_name: String::new(),
                avatar_url: None,
            },
            cookies: vec![SessionCookie {
                domain: "vk.ru".into(),
                path: "/".into(),
                name: "example".into(),
                value: "placeholder".into(),
                secure: true,
                expires_unix: None,
            }],
        };
        file.save(&session).unwrap();
        assert_eq!(file.load().unwrap().unwrap().profile.id, 21);
        session.profile.id = 22;
        file.save(&session).unwrap();
        assert_eq!(file.load().unwrap().unwrap().profile.id, 22);
        file.remove().unwrap();
        file.remove().unwrap();
        assert!(file.load().unwrap().is_none());
    }
}
