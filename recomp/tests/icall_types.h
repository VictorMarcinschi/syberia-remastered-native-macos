// Value types for the icall thunk tests (icall_cases.jsonl describes the same
// layouts in the dump format of boot_game --icalls).
#pragma once
#include <stdint.h>
#include <stdbool.h>
typedef struct { float x, y; } V2;            // 8 bytes: rax on Windows, s0/s1 on arm64
typedef struct { float x, y, z; } V3;         // 12: by pointer / hidden return on Windows
typedef struct { int64_t p; int32_t n; } Span;   // 16: by pointer on Windows, x0/x1 on arm64
typedef struct { double a, b, c; } D3;        // 24: hidden return on both
typedef struct { uint8_t a, b; } B2;          // 2: in a register on both
