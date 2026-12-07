//! Retryable host-side gate for GSP shutdown and DMA retirement.
//!
//! This is nvdriver's prepare-reload policy, not a claim that stock RM stops at
//! every error. Stock 580.178.04 `kgspUnloadRm_IMPL` continues teardown after an
//! RPC error. A live sysfs caller needs stronger guarantees before PCI unbind:
//! preserve one submitted request across timeouts, then require suspend,
//! firmware stop and DMA retirement, in that order.

const ENODEV: i32 = -19;
const EREMOTEIO: i32 = -121;

#[repr(u8)]
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum Phase {
    #[default]
    Idle = 0,
    Reply = 1,
    Suspend = 2,
    Stop = 3,
    Retire = 4,
    Done = 5,
    Rejected = 6,
    TransportStopped = 7,
}

/// All-zero is valid; ownership remains with the caller across every error.
#[derive(Clone, Copy, Debug, Default)]
pub struct Shutdown {
    phase: Phase,
    sequence: u32,
    firmware_status: u32,
}

/// A failed send must say whether retrying could submit the request twice.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum SendError {
    /// The transport confirms that no request was published.
    NotSubmitted(i32),
    /// Publication cannot be ruled out. Retain this sequence and only wait.
    MayBeSubmitted { sequence: u32, errno: i32 },
}

/// Operations act on the same retained firmware queues and DMA owner each time.
/// Every wait must be bounded. `wait_unload` must not discard a timed-out request.
/// For a fire-and-forget request it returns `Ok(0)` without consuming a reply;
/// `wait_suspend` must still confirm completion before firmware stop or retirement.
pub trait ShutdownOps {
    fn firmware_running(&self) -> bool;
    fn send_unload(&mut self) -> Result<u32, SendError>;
    fn wait_unload(&mut self, sequence: u32) -> Result<u32, i32>;
    fn wait_suspend(&mut self) -> Result<(), i32>;
    fn stop_firmware(&mut self) -> Result<(), i32>;
    fn retire_dma(&mut self) -> Result<(), i32>;
}

impl Shutdown {
    pub fn phase(&self) -> Phase {
        self.phase
    }

    pub fn started(&self) -> bool {
        self.phase != Phase::Idle
    }

    pub fn firmware_status(&self) -> u32 {
        self.firmware_status
    }

    /// Continue at the first unconfirmed operation. A successful repeat is a
    /// no-op; a rejected RPC is latched rather than silently resubmitted.
    pub fn advance(&mut self, ops: &mut impl ShutdownOps) -> Result<(), i32> {
        if self.phase == Phase::Idle {
            if ops.firmware_running() {
                self.sequence = match ops.send_unload() {
                    Ok(sequence) => sequence,
                    Err(SendError::NotSubmitted(errno)) => return Err(errno),
                    Err(SendError::MayBeSubmitted { sequence, errno }) => {
                        self.sequence = sequence;
                        self.phase = Phase::Reply;
                        return Err(errno);
                    }
                };
                self.phase = Phase::Reply;
            } else {
                self.phase = Phase::Stop;
            }
        }
        if self.phase == Phase::Reply {
            if !ops.firmware_running() {
                self.phase = Phase::TransportStopped;
                return Err(ENODEV);
            }
            self.firmware_status = match ops.wait_unload(self.sequence) {
                Ok(status) => status,
                Err(error) => {
                    if !ops.firmware_running() {
                        self.phase = Phase::TransportStopped;
                    }
                    return Err(error);
                }
            };
            if self.firmware_status != 0 {
                self.phase = Phase::Rejected;
            } else {
                self.phase = Phase::Suspend;
            }
        }
        if self.phase == Phase::TransportStopped {
            return Err(ENODEV);
        }
        if self.phase == Phase::Rejected {
            return Err(EREMOTEIO);
        }
        if self.phase == Phase::Suspend {
            if !ops.firmware_running() {
                self.phase = Phase::TransportStopped;
                return Err(ENODEV);
            }
            if let Err(error) = ops.wait_suspend() {
                if !ops.firmware_running() {
                    self.phase = Phase::TransportStopped;
                }
                return Err(error);
            }
            self.phase = Phase::Stop;
        }
        if self.phase == Phase::Stop {
            ops.stop_firmware()?;
            self.phase = Phase::Retire;
        }
        if self.phase == Phase::Retire {
            ops.retire_dma()?;
            self.phase = Phase::Done;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use std::vec::Vec;

    #[derive(Default)]
    struct Firmware {
        running: bool,
        fail: Option<&'static str>,
        status: u32,
        stop_transport_on_reply: bool,
        stop_transport_on_suspend: bool,
        ambiguous_send_error: Option<i32>,
        fire_and_forget: bool,
        next_sequence: u32,
        calls: Vec<(&'static str, u32)>,
    }

    impl Firmware {
        fn live() -> Self {
            Self {
                running: true,
                next_sequence: 37,
                ..Self::default()
            }
        }

        fn op(&mut self, name: &'static str, seq: u32) -> Result<(), i32> {
            self.calls.push((name, seq));
            if self.fail == Some(name) {
                self.fail = None;
                Err(-110)
            } else {
                Ok(())
            }
        }
    }

    impl ShutdownOps for Firmware {
        fn firmware_running(&self) -> bool {
            self.running
        }
        fn send_unload(&mut self) -> Result<u32, SendError> {
            let sequence = self.next_sequence;
            self.op("send", sequence).map_err(SendError::NotSubmitted)?;
            self.next_sequence = self.next_sequence.wrapping_add(1);
            if let Some(errno) = self.ambiguous_send_error.take() {
                return Err(SendError::MayBeSubmitted { sequence, errno });
            }
            Ok(sequence)
        }
        fn wait_unload(&mut self, seq: u32) -> Result<u32, i32> {
            if self.fire_and_forget {
                self.calls.push(("no_reply", seq));
                return Ok(0);
            }
            self.op("reply", seq)?;
            if self.stop_transport_on_reply {
                self.running = false;
                return Err(ENODEV);
            }
            Ok(self.status)
        }
        fn wait_suspend(&mut self) -> Result<(), i32> {
            self.op("suspend", 0)?;
            if self.stop_transport_on_suspend {
                self.running = false;
                return Err(ENODEV);
            }
            Ok(())
        }
        fn stop_firmware(&mut self) -> Result<(), i32> {
            self.op("stop", 0)
        }
        fn retire_dma(&mut self) -> Result<(), i32> {
            self.op("retire", 0)
        }
    }

    #[test]
    fn success_confirms_firmware_before_retirement_and_is_cached() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(
            f.calls,
            [
                ("send", 37),
                ("reply", 37),
                ("suspend", 0),
                ("stop", 0),
                ("retire", 0)
            ]
        );
        assert_eq!(s.phase(), Phase::Done);
        let before = f.calls.clone();
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(f.calls, before);
    }

    #[test]
    fn timeout_keeps_the_original_sequence_and_all_dma() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fail = Some("reply");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Reply);
        assert_eq!(f.calls, [("send", 37), ("reply", 37)]);
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(
            f.calls,
            [
                ("send", 37),
                ("reply", 37),
                ("reply", 37),
                ("suspend", 0),
                ("stop", 0),
                ("retire", 0)
            ]
        );
    }

    #[test]
    fn ambiguous_send_retains_its_sequence_without_resubmitting() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.next_sequence = u32::MAX;
        f.ambiguous_send_error = Some(-5);
        assert_eq!(s.advance(&mut f), Err(-5));
        assert_eq!(s.phase(), Phase::Reply);
        assert!(s.started());
        assert_eq!(f.calls, [("send", u32::MAX)]);
        assert_eq!(f.next_sequence, 0);

        f.fail = Some("reply");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Reply);
        assert!(s.started());
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(
            f.calls,
            [
                ("send", u32::MAX),
                ("reply", u32::MAX),
                ("reply", u32::MAX),
                ("suspend", 0),
                ("stop", 0),
                ("retire", 0)
            ]
        );
        assert_eq!(f.next_sequence, 0);
        assert_eq!(s.phase(), Phase::Done);
    }

    #[test]
    fn stopped_transport_after_ambiguous_send_never_resubmits_or_retires() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.ambiguous_send_error = Some(-5);
        assert_eq!(s.advance(&mut f), Err(-5));
        f.running = false;
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(s.phase(), Phase::TransportStopped);
        assert!(s.started());
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(f.calls, [("send", 37)]);
    }

    #[test]
    fn stopped_transport_latches_failure_and_retains_dma() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.stop_transport_on_reply = true;
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(s.phase(), Phase::TransportStopped);
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(f.calls, [("send", 37), ("reply", 37)]);
    }

    #[test]
    fn explicit_firmware_failure_is_latched_without_teardown() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.status = 0x40;
        assert_eq!(s.advance(&mut f), Err(EREMOTEIO));
        assert_eq!(s.firmware_status(), 0x40);
        assert_eq!(f.calls, [("send", 37), ("reply", 37)]);
        assert_eq!(s.phase(), Phase::Rejected);
        let before = f.calls.clone();
        assert_eq!(s.advance(&mut f), Err(EREMOTEIO));
        assert_eq!(f.calls, before);
        assert_eq!(s.phase(), Phase::Rejected);
    }

    #[test]
    fn delayed_suspend_retries_only_confirmation() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fail = Some("suspend");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Suspend);
        assert_eq!(f.calls.last(), Some(&("suspend", 0)));
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(f.calls.iter().filter(|(n, _)| *n == "send").count(), 1);
        assert_eq!(f.calls.iter().filter(|(n, _)| *n == "reply").count(), 1);
    }

    #[test]
    fn fire_and_forget_retries_suspend_without_a_legacy_reply_or_resend() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fire_and_forget = true;
        f.fail = Some("suspend");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Suspend);
        assert!(s.started());
        assert_eq!(f.calls, [("send", 37), ("no_reply", 37), ("suspend", 0)]);
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(
            f.calls,
            [
                ("send", 37),
                ("no_reply", 37),
                ("suspend", 0),
                ("suspend", 0),
                ("stop", 0),
                ("retire", 0)
            ]
        );
        assert_eq!(s.phase(), Phase::Done);
    }

    #[test]
    fn failed_gmc_suspend_drain_latches_stopped_transport_without_retirement() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fire_and_forget = true;
        f.stop_transport_on_suspend = true;
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(s.phase(), Phase::TransportStopped);
        assert!(s.started());
        assert_eq!(f.calls, [("send", 37), ("no_reply", 37), ("suspend", 0)]);

        // A failed EXEC_HS_BINARY drain may have consumed its event. Its old
        // suspended mailbox plus the now-empty queue cannot prove this unload.
        f.stop_transport_on_suspend = false;
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(s.phase(), Phase::TransportStopped);
        assert_eq!(f.calls, [("send", 37), ("no_reply", 37), ("suspend", 0)]);
    }

    #[test]
    fn transport_stopped_between_suspend_retries_never_stops_or_retires() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fire_and_forget = true;
        f.fail = Some("suspend");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Suspend);

        f.running = false;
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(s.phase(), Phase::TransportStopped);
        assert_eq!(s.advance(&mut f), Err(ENODEV));
        assert_eq!(f.calls, [("send", 37), ("no_reply", 37), ("suspend", 0)]);
    }

    #[test]
    fn failed_firmware_stop_never_retires_dma() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fail = Some("stop");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Stop);
        assert!(!f.calls.iter().any(|(n, _)| *n == "retire"));
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(f.calls.iter().filter(|(n, _)| *n == "send").count(), 1);
    }

    #[test]
    fn failed_retirement_retries_without_another_firmware_stop() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fail = Some("retire");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Retire);
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(
            f.calls,
            [
                ("send", 37),
                ("reply", 37),
                ("suspend", 0),
                ("stop", 0),
                ("retire", 0),
                ("retire", 0)
            ]
        );
        assert_eq!(s.phase(), Phase::Done);
    }

    #[test]
    fn partial_boot_still_requires_a_confirmed_hardware_stop() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::default());
        f.fail = Some("stop");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(f.calls, [("stop", 0)]);
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(f.calls, [("stop", 0), ("stop", 0), ("retire", 0)]);
    }

    #[test]
    fn unsubmitted_request_does_not_consume_a_reply() {
        let (mut s, mut f) = (Shutdown::default(), Firmware::live());
        f.fail = Some("send");
        assert_eq!(s.advance(&mut f), Err(-110));
        assert_eq!(s.phase(), Phase::Idle);
        assert!(!s.started());
        assert_eq!(f.calls, [("send", 37)]);
        assert_eq!(s.advance(&mut f), Ok(()));
        assert_eq!(
            f.calls,
            [
                ("send", 37),
                ("send", 37),
                ("reply", 37),
                ("suspend", 0),
                ("stop", 0),
                ("retire", 0)
            ]
        );
    }
}
