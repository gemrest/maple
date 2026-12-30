#include "content.hh"
#include "case.hh"
#include "uri.hh"
#include <cerrno>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {
using maple::Descriptor;

struct Destination {
  Descriptor directory;
  std::string name;
};

auto resolve(std::string_view path) -> std::optional<Destination> {
  if (!path.starts_with('/')) {
    return std::nullopt;
  }

  path.remove_prefix(1);

  Descriptor directory(open(".maple/gmi", O_RDONLY | O_DIRECTORY | O_NOFOLLOW));

  if (directory.get() < 0) {
    return std::nullopt;
  }

  for (;;) {
    const std::size_t separator_offset_bytes = path.find('/');
    auto component = maple::uri::decode_segment(
        path.empty() ? "index.gmi" : path.substr(0, separator_offset_bytes));

    if (!component || component->empty() || *component == "." ||
        *component == "..") {
      return std::nullopt;
    }

    if (separator_offset_bytes == std::string::npos) {
      const std::string_view name(*component);
      const std::size_t last_dot = name.find_last_of('.');

      if (last_dot == std::string_view::npos ||
          !maple::matches_lowercase(name.substr(last_dot), ".gmi")) {
        return std::nullopt;
      }

      return Destination{std::move(directory), std::move(*component)};
    }

    const int child = openat(directory.get(), component->c_str(),
                             O_RDONLY | O_DIRECTORY | O_NOFOLLOW);

    if (child < 0) {
      return std::nullopt;
    }

    directory = Descriptor(child);

    path.remove_prefix(separator_offset_bytes + 1);
  }
}
} // namespace

namespace maple::content {
auto open_read(std::string_view path) -> Descriptor {
  auto destination = resolve(path);

  if (!destination) {
    return Descriptor(-1);
  }

  Descriptor file(openat(destination->directory.get(),
                         destination->name.c_str(),
                         O_RDONLY | O_NOFOLLOW | O_NONBLOCK));
  struct stat status{};

  if (file.get() < 0 || fstat(file.get(), &status) < 0 ||
      !S_ISREG(status.st_mode)) {
    file = Descriptor(-1);
  }

  return file;
}

auto write(std::string_view path, std::string_view body) -> bool {
  auto destination = resolve(path);

  if (!destination) {
    return false;
  }

  struct stat status{};
  const int existing =
      fstatat(destination->directory.get(), destination->name.c_str(), &status,
              AT_SYMLINK_NOFOLLOW);

  if ((existing == 0 && !S_ISREG(status.st_mode)) ||
      (existing < 0 && errno != ENOENT)) {
    return false;
  }

  static unsigned long sequence = 0;
  std::string temporary_name;
  Descriptor file(-1);

  do {
    temporary_name = ".maple-upload-" + std::to_string(getpid()) + "-" +
                     std::to_string(sequence++);
    file = Descriptor(openat(destination->directory.get(),
                             temporary_name.c_str(),
                             O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600));
  } while (file.get() < 0 && errno == EEXIST);

  if (file.get() < 0) {
    return false;
  }

  bool complete = true;

  while (!body.empty()) {
    const ssize_t byte_count = ::write(file.get(), body.data(), body.size());

    if (byte_count < 0 && errno == EINTR) {
      continue;
    }

    if (byte_count <= 0) {
      complete = false;

      break;
    }

    body.remove_prefix(static_cast<std::size_t>(byte_count));
  }

  complete = complete && fsync(file.get()) == 0;

  if (complete) {
    complete =
        renameat(destination->directory.get(), temporary_name.c_str(),
                 destination->directory.get(), destination->name.c_str()) == 0;
  }

  if (!complete) {
    unlinkat(destination->directory.get(), temporary_name.c_str(), 0);
  }

  return complete;
}
} // namespace maple::content
