package ziganalyser

import (
	"path/filepath"
	"testing"
)

// TestCallResolutionThroughLocalsParamsAndSelf locks in the call
// resolution paths for method dispatch: local variables inferred from
// `Type.init(...)` / `mod.Type.init(...)` / `allocator.create(Type)`,
// explicitly annotated locals, typed parameters, and `self.method(...)`
// inside a method body. All sources are written to a temp project,
// indexed like a real scan, and parsed with the resulting GlobalIndex.
func TestCallResolutionThroughLocalsParamsAndSelf(t *testing.T) {
	dir := t.TempDir()
	sources := map[string]string{
		"renderer.zig": `const rl = @import("raylib");

pub const VoxelRenderer = struct {
    tex: rl.Texture2D,

    pub fn init(allocator: std.mem.Allocator) !VoxelRenderer {
        _ = allocator;
        return .{ .tex = undefined };
    }

    pub fn applyLook(self: *VoxelRenderer, camera: rl.Camera3D) void {
        _ = camera;
        self.tex = undefined;
    }

    pub fn setAlbedoTexture(self: *VoxelRenderer, tex: rl.Texture2D) void {
        _ = tex;
        self.applyLook(undefined);
    }

    pub fn deinit(self: *VoxelRenderer) void {
        _ = self;
    }
};
`,
		"texture_atlas.zig": `const std = @import("std");

pub const TextureAtlas = struct {
    texture: u32,

    pub fn init(allocator: std.mem.Allocator) !TextureAtlas {
        _ = allocator;
        return .{ .texture = 0 };
    }
};
`,
		"main.zig": `const std = @import("std");
const texture_atlas = @import("texture_atlas.zig");
const VoxelRenderer = @import("renderer.zig").VoxelRenderer;

pub fn main() !void {
    const allocator = std.heap.page_allocator;
    var renderer = try VoxelRenderer.init(allocator);
    defer renderer.deinit();
    var atlas = try texture_atlas.TextureAtlas.init(allocator);
    renderer.setAlbedoTexture(atlas.texture);
}

pub fn fromParam(renderer: *VoxelRenderer) void {
    renderer.setAlbedoTexture(0);
}

pub fn fromAnnotation() void {
    const renderer: *VoxelRenderer = undefined;
    renderer.setAlbedoTexture(0);
}

pub fn reassigned() void {
    var renderer = try VoxelRenderer.init(undefined);
    renderer = undefined;
    renderer.setAlbedoTexture(0);
}

fn makeThing() u32 {
    return 0;
}

fn unknownReceiver() void {
    var svc = makeThing();
    svc.setAlbedoTexture(0);
}

test "renderer calls in tests stay suppressed" {
    var renderer = try VoxelRenderer.init(std.heap.page_allocator);
    renderer.setAlbedoTexture(0);
}
`,
		"grass_sandbox.zig": `const std = @import("std");
const texture_atlas = @import("texture_atlas.zig");
const VoxelRenderer = @import("renderer.zig").VoxelRenderer;

pub const World = struct {
    pub fn init(allocator: std.mem.Allocator) World {
        _ = allocator;
        return .{};
    }
};

pub const GrassSandbox = struct {
    pub fn init(allocator: std.mem.Allocator) !*GrassSandbox {
        const self = try allocator.create(GrassSandbox);
        self.setup();
        var world = World.init(allocator);
        _ = world;
        var renderer = try VoxelRenderer.init(allocator);
        defer renderer.deinit();
        var atlas = try texture_atlas.TextureAtlas.init(allocator);
        renderer.setAlbedoTexture(atlas.texture);
        return self;
    }

    pub fn setup(self: *GrassSandbox) void {
        _ = self;
    }
};
`,
	}

	paths := make([]string, 0, len(sources))
	for name, src := range sources {
		p := filepath.Join(dir, name)
		if err := writeFile(p, src); err != nil {
			t.Fatalf("write %s: %v", name, err)
		}
		paths = append(paths, p)
	}

	index, err := NewIndexBuilder().BuildIndex(paths)
	if err != nil {
		t.Fatalf("BuildIndex: %v", err)
	}

	callsByFile := map[string][]CallSite{}
	for _, p := range paths {
		fr, err := ParseFile(p, index)
		if err != nil {
			t.Fatalf("ParseFile %s: %v", p, err)
		}
		callsByFile[filepath.Base(p)] = fr.Calls
	}

	findCall := func(file, caller, callee string) (CallSite, bool) {
		for _, c := range callsByFile[file] {
			if c.CallerMethod == caller && c.CalleeName == callee {
				return c, true
			}
		}
		return CallSite{}, false
	}

	checks := []struct {
		file   string
		caller string
		callee string
		owner  string
	}{
		{"main.zig", "main", "VoxelRenderer.setAlbedoTexture", "VoxelRenderer"},
		{"main.zig", "fromParam", "VoxelRenderer.setAlbedoTexture", "VoxelRenderer"},
		{"main.zig", "fromAnnotation", "VoxelRenderer.setAlbedoTexture", "VoxelRenderer"},
		{"main.zig", "reassigned", "VoxelRenderer.setAlbedoTexture", "VoxelRenderer"},
		{"grass_sandbox.zig", "GrassSandbox.init", "VoxelRenderer.setAlbedoTexture", "VoxelRenderer"},
		{"grass_sandbox.zig", "GrassSandbox.init", "GrassSandbox.setup", "GrassSandbox"},
		{"renderer.zig", "VoxelRenderer.setAlbedoTexture", "VoxelRenderer.applyLook", "VoxelRenderer"},
	}
	for _, want := range checks {
		got, ok := findCall(want.file, want.caller, want.callee)
		if !ok {
			t.Errorf("%s: missing CALL %s -> %s; got %+v", want.file, want.caller, want.callee, callsByFile[want.file])
			continue
		}
		if got.CalleeOwner != want.owner {
			t.Errorf("%s: CALL %s -> %s owner = %q, want %q", want.file, want.caller, want.callee, got.CalleeOwner, want.owner)
		}
		if got.ResolvedFile == "" {
			t.Errorf("%s: CALL %s -> %s has empty ResolvedFile", want.file, want.caller, want.callee)
		}
	}

	// Unknown receiver types must not invent method edges. (`makeThing()`
	// itself is a legitimate free-function call; only the receiver call
	// on `svc` must stay unresolved.)
	sawUnknownReceiver := false
	for _, c := range callsByFile["main.zig"] {
		if c.CallerMethod == "unknownReceiver" {
			sawUnknownReceiver = true
			if c.CalleeName == "VoxelRenderer.setAlbedoTexture" {
				t.Errorf("unknownReceiver should not resolve svc method call, got %+v", c)
			}
		}
		if c.CallerMethod == "test:renderer calls in tests stay suppressed" {
			t.Errorf("test body emitted a call edge: %+v", c)
		}
	}
	if !sawUnknownReceiver {
		t.Error("expected the free makeThing() call to still be captured")
	}
}

// TestCallResolutionInControlFlow locks in call extraction inside
// control-flow blocks. Zig wraps `while`/`for` in a labeled_statement
// and their bodies in a block_expression; calls inside the body, the
// loop condition and the while continue clause must all emit edges.
func TestCallResolutionInControlFlow(t *testing.T) {
	dir := t.TempDir()
	src := `const Heap = struct {
    items: []u32,
};

fn applyCommand(sim: u32, item: u32) void {
    _ = sim;
    _ = item;
}

fn heapPop(heap: *Heap) u32 {
    _ = heap;
    return 0;
}

fn foo() void {}

fn bar(it: u32) void {
    _ = it;
}

fn baz() void {}

fn check(n: u32) bool {
    return n > 0;
}

fn advance(p: *u32) void {
    p.* += 1;
}

pub fn run(sim: u32, items: []u32) void {
    var i: usize = 0;
    while (i < items.len) : (i += 1) {
        applyCommand(sim, items[i]);
    }
}

pub fn findPath(heap: *Heap) void {
    while (heap.items.len > 0) {
        const node = heapPop(&heap);
        _ = node;
    }
}

pub fn branch(x: bool) void {
    if (x) {
        foo();
    }
}

pub fn loop(items: []u32) void {
    for (items) |it| {
        bar(it);
    }
}

pub fn guarded(i: *u32) void {
    while (check(i.*)) : (advance(i)) {
        foo();
    }
}

pub fn choose(x: u32) void {
    switch (x) {
        1 => {
            foo();
        },
        else => baz(),
    }
}
`
	path := filepath.Join(dir, "control_flow.zig")
	if err := writeFile(path, src); err != nil {
		t.Fatalf("write control_flow.zig: %v", err)
	}

	index, err := NewIndexBuilder().BuildIndex([]string{path})
	if err != nil {
		t.Fatalf("BuildIndex: %v", err)
	}
	fr, err := ParseFile(path, index)
	if err != nil {
		t.Fatalf("ParseFile: %v", err)
	}

	checks := []struct {
		caller string
		callee string
	}{
		{"run", "applyCommand"},
		{"findPath", "heapPop"},
		{"branch", "foo"},
		{"loop", "bar"},
		{"guarded", "check"},
		{"guarded", "advance"},
		{"guarded", "foo"},
		{"choose", "foo"},
		{"choose", "baz"},
	}
	for _, want := range checks {
		found := false
		for _, c := range fr.Calls {
			if c.CallerMethod == want.caller && c.CalleeName == want.callee {
				found = true
				if c.ResolvedFile == "" {
					t.Errorf("CALL %s -> %s has empty ResolvedFile", want.caller, want.callee)
				}
				break
			}
		}
		if !found {
			t.Errorf("missing CALL %s -> %s; got %+v", want.caller, want.callee, fr.Calls)
		}
	}
}
