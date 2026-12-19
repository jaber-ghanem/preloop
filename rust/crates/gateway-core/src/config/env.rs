//! The process environment as the Python gateway sees it.
//!
//! Python reads variables two ways, and they disagree:
//!
//! - `os.getenv(NAME)` (every `from_env` field and helper): the exact name,
//!   and nothing from a `.env` file. That is [`Env::get`].
//! - Pydantic, for the `Settings` fields `from_env` leaves to it
//!   ([`PYDANTIC_FIELDS`]): the name in any case, the later of two spellings
//!   in environment order winning, and below the environment a `.env` file in
//!   the working directory, whose keys also match in any case. That is
//!   [`Env::setting`].

use std::fs;
use std::io;
use std::path::Path;

use super::dotenv;

pub use super::implicit::PYDANTIC_FIELDS;

/// Environment variables in order, plus the working directory's `.env`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Env {
    /// Names and values in environment order, each exact name once.
    vars: Vec<(String, String)>,
    /// `.env` bindings with their keys lower-cased, each key once: the last
    /// binding wins, as in the dictionary pydantic builds. `None` is a bare
    /// `KEY` line, which pydantic treats as unset.
    dotenv: Vec<(String, Option<String>)>,
}

impl Env {
    /// An environment of `vars`, in order. A repeated name replaces the
    /// earlier value in its place, as assigning to `os.environ` does.
    #[must_use]
    pub fn from_pairs<K, V>(vars: impl IntoIterator<Item = (K, V)>) -> Self
    where
        K: Into<String>,
        V: Into<String>,
    {
        let mut env = Self::default();
        for (name, value) in vars {
            env.set(name.into(), Some(value.into()));
        }
        env
    }

    /// Set (`Some`) or remove (`None`) a variable, keeping its place.
    pub fn set(&mut self, name: String, value: Option<String>) {
        let at = self.vars.iter().position(|(k, _)| *k == name);
        match (at, value) {
            (Some(i), Some(value)) => self.vars[i].1 = value,
            (None, Some(value)) => self.vars.push((name, value)),
            (Some(i), None) => {
                self.vars.remove(i);
            }
            (None, None) => {}
        }
    }

    /// The text of a `.env` file, read the way pydantic reads `env_file`:
    /// python-dotenv syntax, `${NAME}` expanded from earlier lines and then
    /// from this environment.
    #[must_use]
    pub fn with_dotenv(mut self, text: &str) -> Self {
        let bindings = dotenv::values(text, |name| self.get(name));
        let mut folded: Vec<(String, Option<String>)> = Vec::new();
        for (key, value) in bindings {
            let key = key.to_lowercase();
            match folded.iter_mut().find(|(k, _)| *k == key) {
                Some(slot) => slot.1 = value,
                None => folded.push((key, value)),
            }
        }
        self.dotenv = folded;
        self
    }

    /// This process's environment and the `.env` file in the working
    /// directory, if there is one.
    ///
    /// A variable whose name or value is not UTF-8 is left out, as
    /// `std::env::var` would report it missing.
    ///
    /// # Errors
    /// The `.env` file exists but cannot be read or is not UTF-8: Python
    /// fails to import its settings in both cases.
    pub fn from_process() -> io::Result<Self> {
        Self::process_vars().with_dotenv_file()
    }

    /// The process environment alone: what `os.getenv` sees before the
    /// settings module reads `.env`.
    #[must_use]
    pub fn process_vars() -> Self {
        let mut env = Self::default();
        for (name, value) in std::env::vars_os() {
            if let (Ok(name), Ok(value)) = (name.into_string(), value.into_string()) {
                // The C library and `os.environ` keep the first of a
                // repeated name.
                if env.get(&name).is_none() {
                    env.vars.push((name, value));
                }
            }
        }
        env
    }

    /// Add the working directory's `.env`, as the settings module reads it.
    ///
    /// # Errors
    /// The file exists but cannot be read, or is not UTF-8 (the error then
    /// wraps the [`std::string::FromUtf8Error`]).
    pub fn with_dotenv_file(self) -> io::Result<Self> {
        let path = Path::new(".env");
        let file_type = fs::metadata(path).map(|m| m.file_type());
        let readable = file_type.is_ok_and(|t| {
            #[cfg(unix)]
            {
                use std::os::unix::fs::FileTypeExt;
                t.is_file() || t.is_fifo()
            }
            #[cfg(not(unix))]
            {
                t.is_file()
            }
        });
        if !readable {
            return Ok(self);
        }
        let bytes = fs::read(path)?;
        let text =
            String::from_utf8(bytes).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        Ok(self.with_dotenv(&text))
    }

    /// `os.getenv(name)`: the exact name, environment only.
    #[must_use]
    pub fn get(&self, name: &str) -> Option<String> {
        self.vars
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.clone())
    }

    /// What pydantic reads for the field of variable `name`: the last
    /// variable whose name lower-cases to the same text, else the `.env`
    /// binding for it.
    #[must_use]
    pub fn setting(&self, name: &str) -> Option<String> {
        let wanted = name.to_lowercase();
        self.vars
            .iter()
            .rev()
            .find(|(k, _)| k.to_lowercase() == wanted)
            .map(|(_, v)| v.clone())
            .or_else(|| {
                self.dotenv
                    .iter()
                    .find(|(k, _)| *k == wanted)
                    .and_then(|(_, v)| v.clone())
            })
    }

    /// [`Env::setting`] for a pydantic field, [`Env::get`] for any other name.
    #[must_use]
    pub fn read(&self, name: &str) -> Option<String> {
        if PYDANTIC_FIELDS.contains(&name) {
            self.setting(name)
        } else {
            self.get(name)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_reads_ignore_case_and_dotenv() {
        let env = Env::from_pairs([("debug", "1")]).with_dotenv("DEBUG=2\n");
        assert_eq!(env.get("DEBUG"), None);
        assert_eq!(env.get("debug").as_deref(), Some("1"));
    }

    #[test]
    fn settings_take_the_later_spelling_then_dotenv() {
        let env = Env::from_pairs([("PRELOOP_URL", "a"), ("Preloop_Url", "b")]);
        assert_eq!(env.setting("PRELOOP_URL").as_deref(), Some("b"));
        let env = Env::default().with_dotenv("PRELOOP_URL=c\npreloop_url=d\n");
        assert_eq!(env.setting("PRELOOP_URL").as_deref(), Some("d"));
        let env = Env::default().with_dotenv("PRELOOP_URL=c\nPRELOOP_URL\n");
        assert_eq!(env.setting("PRELOOP_URL"), None);
    }

    #[test]
    fn set_keeps_the_place_and_none_removes() {
        let mut env = Env::from_pairs([("a", "1"), ("A", "2")]);
        env.set("a".to_owned(), Some("3".to_owned()));
        assert_eq!(env.setting("A").as_deref(), Some("2"));
        env.set("A".to_owned(), None);
        assert_eq!(env.setting("A").as_deref(), Some("3"));
    }
}
