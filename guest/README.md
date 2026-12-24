# Messages guest gate

Use the macOS guest account that runs Messages. Install the signed `imsg` 0.21.1
binary and copy `imsg-gate` to an absolute path in the guest. Make the gate
executable and set `imsg=` at the top to the binary's absolute path.

In System Settings, turn on **Remote Login** and **Allow full disk access for
remote users**. Under **Allow access for**, choose **Only these users** and add
only the guest account that runs Messages. In the guest's SSH server
configuration, set `AuthenticationMethods publickey`, `PasswordAuthentication no`
and `KbdInteractiveAuthentication no` for key-only login. Keep SIP on, leave
`imsg` without Automation permission for Messages, and never run `imsg launch`.

Use a dedicated host SSH key. Add its public key to the guest user's
`~/.ssh/authorized_keys` with the gate as its forced command:

```text
command="/absolute/guest/path/imsg-gate",restrict ssh-ed25519 <host-public-key> hub-texts
```

In the host's `~/.ssh/config`, give the guest alias one `IdentityFile`. Check any
matching `Host *` entries for additional identity files.

```sshconfig
Host messages-guest
    HostName <guest-hostname-or-address>
    User <guest-user>
    IdentityFile ~/.ssh/hub-texts
```

Set `guest = "messages-guest"` in the host's `[texts]` table. The gate serves new
rows, chat history and files under `~/Library/Messages/Attachments/`. The exact
request `contacts` returns a JSON array of cards from the main and per-source
Address Book databases under `~/Library/Application Support/AddressBook/`.
The gate uses macOS `/usr/bin/sqlite3` to open those databases read-only. Each
card contains `uid`, `first`, `last`, `nickname`, `organization`, `phones` and
`emails`. An unset name is `null`, and phone and email values are arrays.
