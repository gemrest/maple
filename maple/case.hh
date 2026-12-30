#ifndef MAPLE_CASE_HH
#define MAPLE_CASE_HH

#include <algorithm>
#include <cctype>
#include <string_view>

namespace maple {
inline auto matches_lowercase(std::string_view text, std::string_view expected)
    -> bool {
  return std::equal(text.begin(), text.end(), expected.begin(), expected.end(),
                    [](unsigned char character, char lowercase) {
                      return std::tolower(character) == lowercase;
                    });
}
} // namespace maple

#endif
