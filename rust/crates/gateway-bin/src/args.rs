//! `preloop.server`'s command line, parsed the way its `argparse` parser
//! parses it (Python 3.11).
//!
//! The parser has `-h/--help`, `--host HOST`, `--port PORT` (`type=int`),
//! `--debug` and `--init-test-data`. Long options may be abbreviated to any
//! unambiguous prefix and take their value as the next argument or after
//! `=`. Options are handled left to right: a bad value stops at once, `-h`
//! prints the help and exits, and arguments nobody claimed are reported at
//! the end. The program name is `server.py`, as Python prints it.

use gateway_core::config::Port;

/// argparse's usage line.
pub(crate) const USAGE: &str =
    "usage: server.py [-h] [--host HOST] [--port PORT] [--debug] [--init-test-data]";

/// What `-h` prints, to stdout.
pub(crate) const HELP: &str =
    "usage: server.py [-h] [--host HOST] [--port PORT] [--debug] [--init-test-data]

Start the Preloop REST API server

options:
  -h, --help        show this help message and exit
  --host HOST       Host to bind to (default: 0.0.0.0)
  --port PORT       Port to bind to (default: 8000)
  --debug           Run in debug mode
  --init-test-data  Initialize test data
";

/// The parsed arguments.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct Args {
    /// `--host`.
    pub host: Option<String>,
    /// `--port`, as `int()` read it.
    pub port: Option<Port>,
    /// `--debug`.
    pub debug: bool,
    /// `--init-test-data`.
    pub init_test_data: bool,
}

/// How parsing ended, when it did not produce [`Args`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Exit {
    /// `-h`: print [`HELP`] to stdout, exit 0.
    Help,
    /// `parser.error`: print [`USAGE`] and `server.py: error: {message}` to
    /// stderr, exit 2.
    Error(String),
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Action {
    Help,
    Host,
    Port,
    Debug,
    InitTestData,
}

const LONG: &[(&str, Action)] = &[
    ("--help", Action::Help),
    ("--host", Action::Host),
    ("--port", Action::Port),
    ("--debug", Action::Debug),
    ("--init-test-data", Action::InitTestData),
];

/// argparse's `_negative_number_matcher`: `-1` and `-.5` are values, not
/// options, because no option of this parser looks like a number.
fn is_negative_number(arg: &str) -> bool {
    let Some(rest) = arg.strip_prefix('-') else {
        return false;
    };
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    match rest.split_once('.') {
        None => digits(rest),
        Some((whole, fraction)) => {
            (whole.is_empty() || whole.bytes().all(|b| b.is_ascii_digit())) && digits(fraction)
        }
    }
}

/// How argparse's `_parse_optional` classifies one argument.
enum Class<'a> {
    /// A value (`A`).
    Value,
    /// One of the parser's options, with a value given after `=`.
    Known(Action, Option<&'a str>),
    /// Something that looks like an option but is none of them (`O`).
    Unknown,
}

/// The option a string names exactly or by unique prefix.
fn lookup(option: &str) -> Result<Option<Action>, String> {
    if option == "-h" {
        return Ok(Some(Action::Help));
    }
    if let Some((_, action)) = LONG.iter().find(|(name, _)| *name == option) {
        return Ok(Some(*action));
    }
    if !option.starts_with("--") {
        return Ok(None);
    }
    let matches: Vec<&(&str, Action)> = LONG
        .iter()
        .filter(|(name, _)| name.starts_with(option))
        .collect();
    match matches.as_slice() {
        [] => Ok(None),
        [(_, action)] => Ok(Some(*action)),
        many => Err(format!(
            "ambiguous option: {option} could match {}",
            many.iter()
                .map(|(name, _)| *name)
                .collect::<Vec<_>>()
                .join(", ")
        )),
    }
}

/// `_parse_optional`: exact names, then `--opt=value`, then prefixes; then
/// negative numbers and anything with a space are values.
fn classify(arg: &str) -> Result<Class<'_>, String> {
    if !arg.starts_with('-') || arg == "-" {
        return Ok(Class::Value);
    }
    if let Some(action) = lookup(arg)? {
        return Ok(Class::Known(action, None));
    }
    if arg.starts_with("--")
        && let Some((option, value)) = arg.split_once('=')
        && let Some(action) = lookup(option)?
    {
        return Ok(Class::Known(action, Some(value)));
    }
    if is_negative_number(arg) || arg.contains(' ') {
        return Ok(Class::Value);
    }
    Ok(Class::Unknown)
}

fn display(action: Action) -> &'static str {
    match action {
        Action::Help => "-h/--help",
        Action::Host => "--host",
        Action::Port => "--port",
        Action::Debug => "--debug",
        Action::InitTestData => "--init-test-data",
    }
}

/// Python's `repr` of a string, for argparse's messages.
fn repr(text: &str) -> String {
    gateway_core::pylog::repr(text)
}

/// Parse the arguments after the program name.
///
/// # Errors
/// [`Exit::Help`] for `-h`, [`Exit::Error`] with argparse's message.
pub(crate) fn parse(words: &[String]) -> Result<Args, Exit> {
    // argparse classifies every argument before it acts on any, so an
    // ambiguous prefix is reported first. `--` and everything after it are
    // values, which this parser has no positional to take.
    let split = words.iter().position(|a| a == "--").unwrap_or(words.len());
    let mut classes = Vec::with_capacity(words.len());
    for (index, arg) in words.iter().enumerate() {
        classes.push(if index < split {
            classify(arg).map_err(Exit::Error)?
        } else {
            Class::Value
        });
    }
    let mut args = Args::default();
    let mut extras: Vec<&str> = Vec::new();
    let mut index = 0;
    while index < words.len() {
        let arg = words[index].as_str();
        let class = &classes[index];
        index += 1;
        let (action, explicit) = match class {
            Class::Value | Class::Unknown => {
                extras.push(arg);
                continue;
            }
            Class::Known(action, explicit) => (*action, *explicit),
        };
        match action {
            Action::Help | Action::Debug | Action::InitTestData => {
                if let Some(value) = explicit {
                    return Err(Exit::Error(format!(
                        "argument {}: ignored explicit argument {}",
                        display(action),
                        repr(value)
                    )));
                }
                match action {
                    Action::Help => return Err(Exit::Help),
                    Action::Debug => args.debug = true,
                    _ => args.init_test_data = true,
                }
            }
            Action::Host | Action::Port => {
                let value = match explicit {
                    Some(value) => value,
                    None if index < split && matches!(classes[index], Class::Value) => {
                        index += 1;
                        words[index - 1].as_str()
                    }
                    None => {
                        return Err(Exit::Error(format!(
                            "argument {}: expected one argument",
                            display(action)
                        )));
                    }
                };
                if action == Action::Host {
                    args.host = Some(value.to_owned());
                } else {
                    args.port = Some(Port::parse(value).ok_or_else(|| {
                        Exit::Error(format!(
                            "argument --port: invalid int value: {}",
                            repr(value)
                        ))
                    })?);
                }
            }
        }
    }
    if extras.is_empty() {
        Ok(args)
    } else {
        Err(Exit::Error(format!(
            "unrecognized arguments: {}",
            extras.join(" ")
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(args: &[&str]) -> Result<Args, Exit> {
        parse(&args.iter().map(|a| (*a).to_owned()).collect::<Vec<_>>())
    }

    fn error(args: &[&str]) -> String {
        match run(args) {
            Err(Exit::Error(message)) => message,
            other => panic!("{args:?}: {other:?}"),
        }
    }

    #[test]
    fn options_values_and_abbreviations() {
        let parsed = run(&["--po", "81", "--host=::1", "--deb", "--init"]).unwrap();
        assert_eq!(parsed.port, Some(Port::Number(81)));
        assert_eq!(parsed.host.as_deref(), Some("::1"));
        assert!(parsed.debug && parsed.init_test_data);
        assert_eq!(
            run(&["--port=1", "--port", "-1"]).unwrap().port,
            Some(Port::OutOfRange)
        );
        assert_eq!(run(&["--host="]).unwrap().host.as_deref(), Some(""));
    }

    #[test]
    fn errors_match_argparse() {
        assert_eq!(
            error(&["--workers", "2"]),
            "unrecognized arguments: --workers 2"
        );
        assert_eq!(error(&["serve"]), "unrecognized arguments: serve");
        assert_eq!(error(&["--port"]), "argument --port: expected one argument");
        assert_eq!(
            error(&["--host", "--debug"]),
            "argument --host: expected one argument"
        );
        assert_eq!(
            error(&["--port", "eighty"]),
            "argument --port: invalid int value: 'eighty'"
        );
        assert_eq!(
            error(&["--h"]),
            "ambiguous option: --h could match --help, --host"
        );
        assert_eq!(
            error(&["--debug=1"]),
            "argument --debug: ignored explicit argument '1'"
        );
        assert_eq!(
            error(&["--workers", "--port", "eighty"]),
            "argument --port: invalid int value: 'eighty'"
        );
        assert_eq!(
            error(&["--", "--debug"]),
            "unrecognized arguments: -- --debug"
        );
        assert_eq!(
            error(&["--port", "x", "--h"]),
            "ambiguous option: --h could match --help, --host"
        );
        assert_eq!(
            run(&["--host", "-a b"]).unwrap().host.as_deref(),
            Some("-a b")
        );
        assert_eq!(run(&["--host", "-1"]).unwrap().host.as_deref(), Some("-1"));
        assert_eq!(run(&["--po=7"]).unwrap().port, Some(Port::Number(7)));
        assert_eq!(
            run(&["--port", " 8_0 "]).unwrap().port,
            Some(Port::Number(80))
        );
        assert_eq!(error(&["-x"]), "unrecognized arguments: -x");
        assert_eq!(
            error(&["--port=", "1"]),
            "argument --port: invalid int value: ''"
        );
        assert_eq!(
            error(&["--init-test-data=no"]),
            "argument --init-test-data: ignored explicit argument 'no'"
        );
    }

    #[test]
    fn help_is_handled_in_order() {
        assert_eq!(run(&["--workers", "-h"]), Err(Exit::Help));
        assert_eq!(run(&["--he"]), Err(Exit::Help));
        assert!(matches!(run(&["--port", "x", "-h"]), Err(Exit::Error(_))));
    }
}
