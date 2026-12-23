// Minimal WASI (wasm32-wasip1) stdin/stdout/exit bindings for AssemblyScript.

@external("wasi_snapshot_preview1", "fd_read")
declare function wasi_fd_read(fd: u32, iovs: usize, iovsLen: usize, nreadPtr: usize): u32;

@external("wasi_snapshot_preview1", "fd_write")
declare function wasi_fd_write(fd: u32, iovs: usize, iovsLen: usize, nwrittenPtr: usize): u32;

@external("wasi_snapshot_preview1", "proc_exit")
declare function wasi_proc_exit(code: u32): void;

export function abort(
  _message: string | null,
  _fileName: string | null,
  _lineNumber: u32,
  _columnNumber: u32
): void {
  wasi_proc_exit(1);
}

export function readAllStdin(): string {
  const chunkSize: usize = 16384;
  const iovBuf = heap.alloc(8);
  const nreadPtr = heap.alloc(4);
  const chunks = new Array<Uint8Array>();
  let totalBytes: usize = 0;

  while (true) {
    const chunk = new Uint8Array(i32(chunkSize));
    store<u32>(iovBuf, u32(chunk.dataStart), 0);
    store<u32>(iovBuf, u32(chunkSize), 4);
    const err = wasi_fd_read(0, iovBuf, 1, nreadPtr);
    if (err != 0) {
      break;
    }
    const nread = load<u32>(nreadPtr);
    if (nread == 0) {
      break;
    }
    chunks.push(chunk.subarray(0, i32(nread)));
    totalBytes += usize(nread);
  }

  heap.free(iovBuf);
  heap.free(nreadPtr);

  const full = new ArrayBuffer(i32(totalBytes));
  let offset: usize = 0;
  for (let i = 0; i < chunks.length; i++) {
    const c = chunks[i];
    memory.copy(changetype<usize>(full) + offset, c.dataStart, usize(c.byteLength));
    offset += usize(c.byteLength);
  }
  return String.UTF8.decode(full);
}

export function writeStdout(text: string): void {
  const encoded = String.UTF8.encode(text);
  const total = usize(encoded.byteLength);
  const iovBuf = heap.alloc(8);
  const nwrittenPtr = heap.alloc(4);
  let offset: usize = 0;

  while (offset < total) {
    store<u32>(iovBuf, u32(changetype<usize>(encoded) + offset), 0);
    store<u32>(iovBuf, u32(total - offset), 4);
    const err = wasi_fd_write(1, iovBuf, 1, nwrittenPtr);
    if (err != 0) {
      break;
    }
    const nw = load<u32>(nwrittenPtr);
    if (nw == 0) {
      break;
    }
    offset += usize(nw);
  }

  heap.free(iovBuf);
  heap.free(nwrittenPtr);
}
