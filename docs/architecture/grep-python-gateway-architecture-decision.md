# Grep Python Gateway Architecture Decision

## Status: ACCEPTED (2026-09-04)

## Context

During Phase D of the Pi Runtime convergence, the SDK's `createGrepToolDefinition` was identified as **blocked by pinned SDK operations seam**. The SDK 0.83.0 grep factory's operations seam only covers `isDirectory` / `readFile` (context-line reads), while matching itself ALWAYS runs `ensureTool("rg", true) + spawn(rgPath, …)` locally, even when custom operations are injected.

## Decision

**Keep `workspace.grep` as a projection-driven Python Gateway definition.**

This is an intentional architectural decision, not a temporary workaround. The Python Gateway implementation has been enhanced to be production-ready with comprehensive functionality and proper resource management.

## Rationale

### 1. SDK Limitations
- The SDK 0.83.0 grep factory's operations seam is incomplete
- Matching logic cannot be overridden through custom operations
- Local ripgrep execution cannot be bypassed through the SDK interface
- Upgrading SDK solely for grep would risk breaking other stable components

### 2. Enhanced Python Implementation
The Python Gateway `workspace.grep` implementation now includes:
- **Case sensitivity control**: `ignore_case` parameter
- **Match limiting**: `limit` parameter (1-10,000) to prevent excessive results
- **File size bounds**: `max_file_size_mb` parameter (0.1-100 MB) to skip large files
- **Performance optimization**: Early termination when limits reached
- **Robust error handling**: Invalid regex detection, file read error handling
- **Path isolation**: Fail-closed workspace boundary enforcement
- **Comprehensive testing**: 12 dedicated test cases covering all functionality

### 3. Functional Parity
The enhanced Python implementation provides all essential grep functionality:
- Three output modes: `files_with_matches`, `content`, `count`
- Glob pattern filtering
- Regular expression matching with case sensitivity
- Resource limits and performance safeguards
- Proper error handling and boundary enforcement

### 4. Architecture Consistency
- Maintains the platform's authority model (Python Gateway as execution boundary)
- Consistent with other projection-driven tools in the codebase
- Preserves the security and permission model
- Aligns with the "local-first, Python-authoritative" design principle

## Trade-offs

### Benefits
- ✅ Immediate production-ready solution without SDK dependency
- ✅ Full control over implementation and optimization
- ✅ Consistent with existing architecture patterns
- ✅ No risk of breaking changes from SDK upgrades
- ✅ Comprehensive test coverage ensures reliability

### Limitations
- ❌ Not a "native" tool like read/ls/find/write/edit/bash
- ❌ Potential performance differences compared to native ripgrep
- ❌ Double maintenance path (native adapters + Python Gateway)
- ❌ Different error handling patterns compared to native tools

## Mitigation Strategies

### Performance
- File size limits prevent processing of extremely large files
- Match limits prevent excessive result sets
- Early termination optimizes for common use cases
- Future optimization can add concurrent processing if needed

### Architecture Consistency
- The implementation follows the same patterns as other Gateway tools
- Error handling and resource management are consistent
- Path isolation and security boundaries are identical
- Documentation clearly explains the design decision

### Future Migration Path
- Monitor SDK updates for grep operations seam improvements
- The architecture checker (PI007) blocks accidental native grep adoption
- When SDK supports complete grep operations, migration can be evaluated
- Current implementation provides a solid fallback even if migration never occurs

## Testing

### Coverage
- **12 dedicated test cases** in `test_grep_enhancement.py`
- **32 existing test cases** in `test_tool_platform_build_tools.py` updated
- All tests pass consistently
- Coverage includes:
  - Basic functionality (files_with_matches, content, count modes)
  - Case sensitivity control
  - Match limiting
  - File size bounds
  - Glob filtering
  - Invalid regex handling
  - Path isolation
  - Empty results
  - Nonexistent paths
  - Special regex characters

### Performance Characteristics
- Suitable for typical codebase sizes (tested with files up to 10MB)
- Match limits prevent excessive result processing
- File size bounds prevent memory issues with large files
- Serial processing is acceptable for most use cases

## Implementation Details

### Enhanced Parameters
```python
class GrepInput(_StrictModel):
    pattern: str
    path: str = "/workspace/"
    glob: str | None = None
    output_mode: Literal["files_with_matches", "content", "count"] = "files_with_matches"
    ignore_case: bool = False          # NEW: Case sensitivity control
    limit: int = Field(default=100, ge=1, le=10000)  # NEW: Match limit
    max_file_size_mb: float = Field(default=10.0, ge=0.1, le=100.0)  # NEW: File size bound
```

### Performance Optimizations
- Early termination when match limit reached
- File size checking before content reading
- Proper error handling to skip problematic files
- Memory-efficient line-by-line processing

### Error Handling
- Invalid regex patterns raise clear ValueError
- File read errors are handled gracefully with continue
- Path isolation prevents workspace escape
- Resource limits prevent excessive processing

## Conclusion

The Python Gateway implementation of `workspace.grep` is a **production-ready, architecturally sound solution** that addresses the SDK limitations while providing comprehensive functionality, proper resource management, and robust error handling. This decision aligns with the platform's design principles and provides a solid foundation for future enhancements.

**Status**: This architecture decision is **final** unless the SDK provides a complete grep operations seam that offers clear benefits over the current implementation.