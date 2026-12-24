"""Registry of DB columns covered by app-layer encryption (#553).

Single source of truth for the resumable migration (terrapod.cli.encryption_migrate).
Each entry is a ``(table, column)`` whose model column is ``EncryptedText``. Keep
this in sync with the model definitions; the source-introspection test asserts the
model columns are EncryptedText, and the migration drives off this list.
"""

# (table_name, column_name) — all TEXT columns; id is the uuid primary key.
# The purpose every encrypted DB column is bound under (envelope format 2).
#
# One value for all of them rather than per-column: what the binding has to
# achieve is that a column ciphertext cannot be opened by the surface that
# decrypts Pulumi secrets, and a single domain separator does that completely.
# Per-column binding would additionally stop a ciphertext being MOVED between
# columns, which is worth having -- but `EncryptedText` is declared as a bare
# class on all of the columns below, so it would mean changing every one of
# those declarations to carry its own name. Left as later hardening rather than
# bundled into a security fix.
PURPOSE_COLUMN = "column"

ENCRYPTED_COLUMNS: list[tuple[str, str]] = [
    ("certificate_authority", "ca_key_pem"),
    ("oidc_signing_keys", "private_key_pem"),
    ("variables", "value"),
    ("variable_set_variables", "value"),
    ("vcs_connections", "token"),
    ("vcs_connections", "webhook_secret"),
    ("notification_configurations", "token"),
    # Both converted to EncryptedText by #1140 over an existing TEXT column, so
    # neither needed a migration — and that is exactly why this list was not
    # revisited alongside them. They were absent for two releases.
    #
    # Absence here is silent and it is not only about new rows. This list is the
    # sole driver of the loop in `cli.encryption_migrate`, so an unlisted column
    # is visited by neither `encrypt` nor `decrypt`: pre-existing rows stay
    # plaintext, `decrypt`-before-disable leaves them unreadable once the key is
    # gone, and — the one that matters most — a DEK rotation never re-keys them.
    # An operator rotating BECAUSE they believe a key is compromised would not
    # have rotated the provider-signing key or the run-task HMAC keys, and the
    # compromised DEK still decrypts both.
    ("gpg_keys", "private_key"),
    ("run_tasks", "hmac_key"),
    # The HMAC key for the four stateless token families (#1994). Listed with
    # the CA key above for the same reason, and the consequence of omitting it is
    # sharper than for most: `auth.token_signing` REFUSES a stored value it
    # cannot decode, so a DEK rotation that skipped this column would not degrade
    # quietly — the API would fail to start.
    ("token_signing_keys", "key"),
    # The three ansible inventory variable surfaces (#1967). A host variable is
    # an ordinary place for an `ansible_become_password`, so the column is
    # encrypted and `sensitive` is left to mean masking alone -- a column cannot
    # be conditionally encrypted, so the two are orthogonal rather than one
    # implying the other.
    ("inventory_host_vars", "value"),
    ("inventory_group_vars", "value"),
    ("inventory_global_vars", "value"),
    # A run's own `-var` values (#2377). `go-tfe`'s `RunVariable` carries no
    # sensitive flag, so any of them may be a secret the practitioner typed on
    # a command line; the column holds the whole JSON document rather than one
    # value, which is why it is TEXT.
    ("runs", "run_variables"),
]
