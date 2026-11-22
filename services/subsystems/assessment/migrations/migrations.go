// Package migrations owns assessment database (asm) migrations.
package migrations

import "embed"

//go:embed *.sql
var FS embed.FS
