# Mocked tuning regressions

These tests make no requests to physical gates. They exercise clock resets,
confirmed-frequency handling, receiver-sample capture, write failures and
strict threshold validation. HTTP authentication is covered by RH's native
Sensor Tuning tests.

Set `RH_SOURCE` to a RotorHazard source checkout and use a Python environment
with that checkout's server requirements installed:

```powershell
$env:RH_SOURCE = 'C:\path\to\RotorHazard'
python -m unittest discover -s tests -p test_tuning.py
python -m unittest discover -s tests -p test_replay.py
```

`test_replay.py` covers recovering passes missed while the event stream was
down: the first connection's baseline, a reconnect, a gate reboot and passes
older than the gate's record of 64.

Receiver sampling is injected during the three-second capture wait, so these
checks are deterministic and do not measure radio detection accuracy.
