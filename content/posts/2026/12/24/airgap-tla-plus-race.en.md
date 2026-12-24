---
title: "The Network Was Off and a Request Went Out: A Race Found with TLA+"
description: "Modeling an Air-Gap switch in TLA+ exposed a race that let a request leave after the app showed the network as off. How the counterexample led to cancelling and draining requests."
date: 2026-12-24T13:00:00+09:00
tags: [tla-plus, concurrency, rust, security, locite]
---

[Locite](https://github.com/skyoo2003/locite) has a switch called Air-Gap. While it is on, the app sends no network requests. It is on by default and lifts only while you download a model or check for updates. For an app that reads your documents, this is the most important promise it makes.

The implementation looked simple. It checked the switch before sending a request, and it had unit tests. Then I modeled it in TLA+, and the model found a way for a request to leave after the screen said Air-Gap was on.

## Between the check and the send

This was the original code, cut down to the relevant parts.

```rust
pub async fn get(&self, purpose: NetPurpose, url: &str) -> Result<Response, NetError> {
    // ...
    self.guard.check(purpose, host)?;   // check the switch
    self.http.get(url).send().await     // DNS lookup, connect, TLS, send
}

pub fn set_enabled(&self, db: &Db, on: bool) -> Result<(), StorageError> {
    db.set_setting(SETTING, if on { "1" } else { "0" })?;
    self.enabled.store(on, Ordering::SeqCst);
    Ok(())
}
```

Neither function is wrong by itself. The trouble is that time passes between the end of `check` and the moment `send` sends the request. While the app resolves a name and opens a connection, the user can turn the switch on.

Unit tests rarely catch this. Testing that a request is blocked while the switch is on is easy. Testing every order in which the two operations can interleave is not.

## Writing the model

[TLA+](https://lamport.azurewebsites.net/tla/tla.html) is a language for describing the state of a system and the actions that change it. Its model checker, TLC, tries every possible order within the bounds you set and reports one that breaks a condition.

The model holds only the parts where order matters. Turning the switch on becomes two steps, saving to the database and changing memory. A request also becomes two, checking and sending. This is the send step from the first model, shortened:

```text
RequestSend(r) ==
    /\ rpc[r] = "checked"
    /\ rpc' = [rpc EXCEPT ![r] = "sent"]
    /\ sentAfterOnAck' = (sentAfterOnAck \/ UserExpectsOn)

NoSendAfterOnAck == ~sentAfterOnAck
```

`UserExpectsOn` means that the screen shows Air-Gap on and no request to turn it off is in progress. If a request leaves in that state, `sentAfterOnAck` becomes true and the condition breaks. The condition is about **what the user saw on screen**. A user who sees "on" trusts that no request will leave.

I set the bounds at 3 switch changes, 2 requests, and 2 app restarts, and ran it.

## A counterexample in six states

TLC found one right away. I reran the model from [the original commit](https://github.com/skyoo2003/locite/tree/1ed4f4b41cb006eb2dc06cd6902748770a4c7ba0/verification/airgap) for this post, and this table shows its output.

| State | What happened | Database | Memory | Screen | Request |
|---:|---|---|---|---|---|
| 1 | Start | off | off | off | idle |
| 2 | The user starts turning the switch on | off | off | off | idle |
| 3 | The database saves "on" | on | off | off | idle |
| 4 | A request passes the check | on | off | off | checked |
| 5 | Memory changes and the call returns Ok | on | on | on | checked |
| 6 | The request goes out | on | on | **on** | **sent** |

In state 4 the switch was still off, so `check` did its job. Nothing checks the request again before it leaves in state 6.

## When the saved value and memory disagree

The model found a second problem. If two switch changes overlap, the database and memory can end up with different values.

| Step | Turning on | Turning off | Database | Memory |
|---:|---|---|---|---|
| 1 | Saves "on" | | on | off |
| 2 | | Saves "off" | off | off |
| 3 | | Sets memory to off | off | off |
| 4 | Sets memory to on | | off | on |

The screen shows Air-Gap on, but the app comes back with it off after a restart.

This could not happen in the app at the time. The command that changes the switch was a synchronous function, so calls ran one by one. The model showed it only in a configuration where changes may overlap. To see whether the real code could do it, I added a 2 ms pause between the save and the memory change and ran pairs of changes at the same time. In 8 of 300 pairs, the values disagreed. Making that command async would have brought the bug into the app.

## Cancel, then wait until everything is done

The simplest fix is to hold a lock for the whole request. A model file can be several gigabytes, though. Turning the switch on during a download would freeze the app until the download ended.

Instead, turning the switch on cancels the requests in progress and returns once they are all gone. The fix has three parts.

First, a request [registers itself before](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/security/airgap.rs#L169) it checks the switch.

```rust
*lock(&self.in_flight) += 1;
let req = InFlight(self);
self.check(purpose, host, hop)?;
Ok(req)
```

In the other order, the same gap opens between the check and the registration. The switch could see zero requests and return, and then a request that had already passed the check could leave.

Second, a request watches the switch while it is being sent.

```rust
let resp = tokio::select! {
    biased;
    () = self.guard.turned_on() => return Err(SecurityError::AirGapEnabled.into()),
    r = get.send() => r.map_err(|e| NetError::Http(e.without_url()))?,
};
```

When the switch turns on, the send in progress is dropped. [`Body::chunk`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/net.rs), which reads the response body, later got the same treatment.

Third, after changing memory, the switch waits until no request is in flight.

```rust
self.on.send_replace(on);
if on {
    let mut n = lock(&self.in_flight);
    while *n > 0 {
        n = self.drained.wait(n).unwrap_or_else(PoisonError::into_inner);
    }
}
```

The screen shows "on" only after this function returns. A mutex around the whole change prevents the second problem as well.

## Checks that pass when the app hangs

The fixed model met every condition. Those conditions only say that nothing bad happens, though. If turning the switch on never returned, the screen would never show "on", and no condition could break. The app would hang and the checks would still pass.

So I added a condition that turning it on always finishes.

```text
OnReturns ==
    /\ \A t \in Toggles : tpc[t] = "drain" ~> tpc[t] /= "drain"
    /\ \A l \in Lifts : lpc[l] = "drain" ~> lpc[l] /= "drain"
```

`~>` means that once the left side is true, the right side eventually becomes true. The switch must finish even if a server stalls its response forever, so the model does not assume that a response ever ends. If I remove the part that watches the switch while reading a body, the four older conditions still pass and only `OnReturns` fails.

The current model also covers lifting Air-Gap for the length of one network action. I reran [`tests/airgap/run.sh`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/tests/airgap/run.sh) for this post, and all five conditions passed on 453,243 states.

## A problem outside the model

The model assumes that a value saved to the database stays there. On macOS that may not hold. After `fsync` returns, the data may still be only in the drive's cache, and [Apple's documentation](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fsync.2.html) points to `F_FULLFSYNC` for a stronger guarantee. SQLite exposes it as [`fullfsync`](https://www.sqlite.org/pragma.html), which is off by default.

If the power failed right after you turned the switch on, the app could start with it off. Locite now turns `fullfsync` on just for saving this setting. One save went from 0.04 ms to 3.95 ms, once per change of the switch. Applying it to every write would have taken a document commit from 0.3 ms to 16 ms, so I kept it narrow.

## What is checked and what isn't

- The model is finite. It covers every order within 3 switch changes, 2 requests, 2 temporary lifts, and 2 restarts. It is not a proof for all cases.
- Keeping the model and the code the same is manual work. Comments in the model map each action to a function.
- The check does not run in CI. I run it by hand when the related code changes.
- The model does not include requests that bypass the app's network module. A separate check guards against those.
- I have not tested a real power loss.

## Wrapping up

This is a common kind of bug. Code that checks a permission and then acts on it leaves a gap in which the permission can change. When the work can be cancelled, register it first, then check, and have the side that revokes permission clear all registered work before it returns.

The first model was one small file about requests and a switch, and checking all of it took about 6 seconds. You don't need to specify a whole app for TLA+ to be useful. Pick one promise you make to users and write down only the parts where order matters. Along with "nothing bad happens", write down "it eventually finishes".

The model and the code are in [`tests/airgap`](https://github.com/skyoo2003/locite/tree/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/tests/airgap) and [`airgap.rs`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/security/airgap.rs) at [github.com/skyoo2003/locite](https://github.com/skyoo2003/locite).
