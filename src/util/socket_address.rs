use std::collections::{HashMap, HashSet};
use std::fmt::{Debug, Display, Formatter};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::str::FromStr;
use std::sync::{Mutex, OnceLock};

use serde::de::Error;
use serde::{Deserialize, Deserializer};

#[derive(Debug, Clone)]
pub enum UnixOrTCPSocketAddress {
	TCPSocket(SocketAddr),
	UnixSocket(PathBuf),
	SystemdSocket(String),
}

static SYSTEMD_SOCKETS: OnceLock<Mutex<SystemdSockets>> = OnceLock::new();

struct SystemdSockets {
	names: Vec<String>,
	fds: listenfd::ListenFd,
	prepared: HashMap<usize, std::net::TcpListener>,
}

/// Read socket activation environment variables before starting any threads.
///
/// # Safety
///
/// No other threads may be accessing the environment.
pub unsafe fn init_systemd_sockets() {
	SYSTEMD_SOCKETS.get_or_init(|| {
		let names = std::env::var("LISTEN_FDNAMES")
			.unwrap_or_default()
			.split(':')
			.map(str::to_owned)
			.collect();
		let fds = if std::env::var("LISTEN_PID")
			.ok()
			.and_then(|s| s.parse().ok())
			== Some(std::process::id())
		{
			listenfd::ListenFd::from_env()
		} else {
			listenfd::ListenFd::empty()
		};
		Mutex::new(SystemdSockets {
			names,
			fds,
			prepared: HashMap::new(),
		})
	});
}

fn socket_index(names: &[String], count: usize, name: &str) -> std::io::Result<usize> {
	let mut matches = names.iter().enumerate().filter(|(_, n)| *n == name);
	match (matches.next(), matches.next()) {
		(Some((index, _)), None) if names.len() == count => Ok(index),
		_ => Err(std::io::Error::new(
			std::io::ErrorKind::InvalidInput,
			format!("Expected exactly one inherited socket named {name:?} in LISTEN_FDNAMES"),
		)),
	}
}

impl SystemdSockets {
	fn prepare(&mut self, name: &str) -> std::io::Result<usize> {
		let index = socket_index(&self.names, self.fds.len(), name)?;
		if !self.prepared.contains_key(&index) {
			let listener = self.fds.take_tcp_listener(index)?.ok_or_else(|| {
				std::io::Error::other(format!("Inherited socket {name:?} was already taken"))
			})?;
			if !socket2::SockRef::from(&listener).is_listener()? {
				return Err(std::io::Error::other(format!(
					"Inherited socket {name:?} is not listening"
				)));
			}
			listener.set_nonblocking(true)?;
			self.prepared.insert(index, listener);
		}
		Ok(index)
	}
}

/// Validate inherited HTTP listeners before starting the server.
pub fn validate_systemd_sockets<'a>(
	addresses: impl IntoIterator<Item = &'a UnixOrTCPSocketAddress>,
) -> std::io::Result<()> {
	let mut names = HashSet::new();
	for address in addresses {
		if let UnixOrTCPSocketAddress::SystemdSocket(name) = address {
			if !names.insert(name) {
				return Err(std::io::Error::other(format!(
					"Inherited socket {name:?} is configured for multiple HTTP endpoints"
				)));
			}
			let sockets = SYSTEMD_SOCKETS
				.get()
				.ok_or_else(|| std::io::Error::other("Socket activation was not initialized"))?;
			sockets.lock().unwrap().prepare(name)?;
		}
	}
	Ok(())
}

/// Take a named TCP listener once, without binding a replacement.
pub fn take_systemd_socket(name: &str) -> std::io::Result<tokio::net::TcpListener> {
	let sockets = SYSTEMD_SOCKETS
		.get()
		.ok_or_else(|| std::io::Error::other("Socket activation was not initialized"))?;
	let mut sockets = sockets.lock().unwrap();
	let index = sockets.prepare(name)?;
	let listener = sockets.prepared.remove(&index).unwrap();
	tokio::net::TcpListener::from_std(listener)
}

impl Display for UnixOrTCPSocketAddress {
	fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
		match self {
			UnixOrTCPSocketAddress::TCPSocket(address) => {
				write!(formatter, "http://{}", address)
			}
			UnixOrTCPSocketAddress::UnixSocket(path) => {
				write!(formatter, "http+unix://{}", path.to_string_lossy())
			}
			UnixOrTCPSocketAddress::SystemdSocket(name) => {
				write!(formatter, "systemd:{}", name)
			}
		}
	}
}

impl<'de> Deserialize<'de> for UnixOrTCPSocketAddress {
	fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
	where
		D: Deserializer<'de>,
	{
		let string = String::deserialize(deserializer)?;
		let string = string.as_str();

		if let Some(name) = string.strip_prefix("systemd:") {
			if name.is_empty() || name.contains(':') {
				return Err(Error::custom("Expected systemd:<socket-name>"));
			}
			Ok(UnixOrTCPSocketAddress::SystemdSocket(name.to_owned()))
		} else if string.starts_with("/") {
			Ok(UnixOrTCPSocketAddress::UnixSocket(
				PathBuf::from_str(string).map_err(Error::custom)?,
			))
		} else {
			Ok(UnixOrTCPSocketAddress::TCPSocket(
				SocketAddr::from_str(string).map_err(Error::custom)?,
			))
		}
	}
}

#[cfg(test)]
mod tests {
	use super::*;
	use serde::Deserialize;

	#[test]
	fn socket_addresses() {
		#[derive(Deserialize)]
		struct Config {
			addr: UnixOrTCPSocketAddress,
		}
		for (address, display) in [
			("127.0.0.1:3900", "http://127.0.0.1:3900"),
			("[::1]:3900", "http://[::1]:3900"),
			("/run/garage.sock", "http+unix:///run/garage.sock"),
			("systemd:s3", "systemd:s3"),
		] {
			let config: Config = toml::from_str(&format!("addr = {address:?}")).unwrap();
			assert_eq!(config.addr.to_string(), display);
		}
		for address in ["systemd:", "systemd:s3:admin"] {
			assert!(toml::from_str::<Config>(&format!("addr = {address:?}")).is_err());
		}
	}

	#[test]
	fn named_socket_selection() {
		let names = vec!["admin".into(), "s3".into()];
		assert_eq!(socket_index(&names, 2, "s3").unwrap(), 1);
		assert!(socket_index(&names, 2, "web").is_err());
		assert!(socket_index(&names, 1, "s3").is_err());
		assert!(socket_index(&["s3".into(), "s3".into()], 2, "s3").is_err());
		assert!(socket_index(&[], 0, "s3").is_err());
	}
}
