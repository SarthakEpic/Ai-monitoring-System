#pragma once

#include <filesystem>
#include <map>
#include <string>
#include <vector>

// Shared application-level helpers: executable-relative path resolution and
// the local JSONL runtime event log. Extracted from the former main.cpp
// monolith so modules such as the inference host can use them directly.

std::wstring WidenAscii(const std::string& text);
std::wstring GetExecutableDir();
std::wstring ResolveExistingPath(const std::vector<std::wstring>& candidates);
std::string ResolveExistingPathString(const std::vector<std::filesystem::path>& candidates);
std::string ToUpperAscii(std::string text);
std::string JsonEscape(const std::string& value);
void AppendRuntimeLog(const std::string& event, const std::map<std::string, std::string>& fields);
